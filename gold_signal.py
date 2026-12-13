"""ゴールド 1時間足ブレイク サイン（GitHub Actionsで動かし、サインが出たらIssueのコメントで通知）

ルール（20年分の検証で決めた最終版）
- 1時間足の終値が直近20本の高値を上抜けたら買い、安値を下抜けたら売り（次の足の始値で入る）
- 入るのは UTC7〜20時（日本時間16時〜翌5時台）に始まる足だけ
- 損切り: 入値から ATR(14)×2 / 終値で損切り幅と同じだけ利益が乗ったら損切りを建値へ
- 決済: 終値が直近20本の逆側を抜けたら、次の足の始値で決済
- 月の確定利益が +0.5% に届いたら、月末まで新しく入らない
- 1回の損切りで資金の1%（資金10万ドル・1ロット=100オンス）

動かし方
- 1回だけ判定: python gold_signal.py
- 毎時判定を続ける: LOOP_MINUTES=330 python gold_signal.py（毎時5分ごろに判定し、状態をコミット）
- GitHubの定期実行は遅れたり抜けたりするので、前回判定した足より後に起きたことは、遅れてもまとめて通知する
"""
import os, re, sys, time, subprocess
import pandas as pd, numpy as np, warnings
from datetime import datetime, timezone, timedelta
warnings.filterwarnings("ignore")
try:
    import dukascopy_python.compat as duka
except Exception:
    import dukascopy_python as duka

BALANCE, RISK, CONTRACT, MONTH_TARGET = 100000, 0.01, 100, 0.5
OWNER = "ojplmokn-rgb"
STATE_DIR = "data/state"
LAST_BAR_FP = f"{STATE_DIR}/last_bar.txt"
JST = timedelta(hours=9)
ON_ACTIONS = bool(os.environ.get("GITHUB_ACTIONS"))
os.makedirs(STATE_DIR, exist_ok=True)

jst = lambda ts: (ts + JST).strftime("%m/%d %H:%M")
lots_for = lambda r: max(np.floor(BALANCE * RISK / (r * CONTRACT) * 100) / 100, 0.01)
month_of = lambda ts: ts.strftime("%Y-%m")
side_of = lambda p: "買い" if p == 1 else "売り"

def run(*a):
    return subprocess.run(list(a), capture_output=True, text=True)

def notify(text, month):
    """その月のIssueにコメントして、GitHubアプリに通知する"""
    print("（通知）\n" + text)
    if not ON_ACTIONS:
        return
    fp = f"{STATE_DIR}/issue_{month.replace('-', '')}.txt"
    num = open(fp).read().strip() if os.path.exists(fp) else None
    if not num:
        r = run("gh", "issue", "create", "--title", f"{month} ゴールド サイン通知", "--assignee", OWNER,
                "--body", f"@{OWNER} {month} のゴールド（1時間足ブレイク）のサインをコメントで届けます。\n\n"
                          "価格はDukascopyのデータです。MT4の価格とは少しずれるので、注文前にMT4で確認してください。\n※デモ口座での検証用です。")
        m = re.search(r"/issues/(\d+)", r.stdout)
        if not m:
            print("通知を作れませんでした：", r.stderr[:300]); return
        num = m.group(1); open(fp, "w").write(num)
    r = run("gh", "issue", "comment", num, "--body", f"@{OWNER} " + text)
    if r.returncode != 0:
        print("通知できませんでした：", r.stderr[:300])

def save_state():
    if not ON_ACTIONS:
        return
    run("git", "config", "user.name", "github-actions"); run("git", "config", "user.email", "actions@github.com")
    run("git", "add", "-A", STATE_DIR)
    if run("git", "diff", "--cached", "--quiet").returncode == 0:
        return
    run("git", "commit", "-m", f"ゴールド サイン {(datetime.now(timezone.utc) + JST).strftime('%Y-%m-%d %H:%M')}")
    for _ in range(3):
        if run("git", "pull", "--rebase").returncode == 0 and run("git", "push").returncode == 0:
            return
        time.sleep(5)
    print("状態を保存できませんでした")

def load_bars():
    now = datetime.now(timezone.utc)
    df = None
    for i in range(3):
        try:
            df = duka.fetch("XAU/USD", duka.INTERVAL_HOUR_1, duka.OFFER_SIDE_BID, now - timedelta(days=120), now); break
        except Exception as e:
            print("取得やり直し…", e); time.sleep(10)
    if df is None or len(df) == 0:
        return None
    df = df.reset_index(); df.columns = [str(c).lower() for c in df.columns]
    tcol = next(c for c in df.columns if "time" in c or "date" in c or c == "index")
    df.index = pd.to_datetime(df[tcol], utc=True).dt.tz_convert(None)
    if "volume" in df.columns: df = df[df["volume"] > 0]
    df = df[["open", "high", "low", "close"]].astype(float)
    df = df[df.index <= pd.Timestamp(now.replace(tzinfo=None)) - pd.Timedelta(hours=1)]   # 確定した足だけ
    df = df[df.index.dayofweek < 5]
    if os.environ.get("TEST_DROP"): df = df.iloc[:-int(os.environ["TEST_DROP"])]
    return df

def check(test=False):
    df = load_bars()
    if df is None:
        print("データを取得できませんでした"); return
    O, H, L, C = (df[c].values for c in ["open", "high", "low", "close"]); T = df.index; n = len(C)
    print(f"データ: {T[0]}〜{T[-1]}（UTC・{n}本）")
    pc = np.r_[C[0], C[:-1]]
    ATR = pd.Series(np.maximum(H - L, np.maximum(abs(H - pc), abs(L - pc)))).ewm(alpha=1/14, adjust=False).mean().values
    HH = pd.Series(H).rolling(20).max().shift(1).values; LL = pd.Series(L).rolling(20).min().shift(1).values
    HOUR = T.hour.values
    last = n - 1

    # ---- ルールどおりに動かし、足ごとに起きたことを記録 ----
    pos = 0; month_pnl = {}; trades = []; ev = []          # ev: (足の番号, 種類, 内容)
    for t in range(30, n):
        if pos != 0:
            ex = None
            if (pos == 1 and L[t] <= stop) or (pos == -1 and H[t] >= stop):
                ex = min(O[t], stop) if pos == 1 else max(O[t], stop); why = "建値決済" if be else "損切り"
            elif (pos == 1 and C[t] < LL[t]) or (pos == -1 and C[t] > HH[t]):
                if t + 1 < n: ex = O[t + 1]; why = "逆ブレイク決済"
                else: ev.append((t, "EXIT_NOW", (pos, e0, risk))); continue
            elif not be and pos * (C[t] - e0) >= risk:
                stop = e0; be = True; ev.append((t, "BE", (pos, e0)))
            if ex is not None:
                pnl = pos * (ex - e0) / risk * RISK * 100
                mo = month_of(T[t]); before = month_pnl.get(mo, 0); month_pnl[mo] = before + pnl
                trades.append((ti, T[t], pos, e0, ex, why, pnl)); ev.append((t, "CLOSED", (pos, why, e0, ex, pnl)))
                if before < MONTH_TARGET <= month_pnl[mo]: ev.append((t, "TARGET", mo))
                pos = 0
                if why == "逆ブレイク決済": continue
        if pos == 0:
            nxt = T[t] + pd.Timedelta(hours=1)
            if month_pnl.get(month_of(nxt), 0) >= MONTH_TARGET: continue
            d = 1 if C[t] > HH[t] else (-1 if C[t] < LL[t] else 0)
            if not d: continue
            if t + 1 < n:
                if 7 <= HOUR[t + 1] <= 20:
                    pos = d; e0 = O[t + 1]; risk = 2 * ATR[t]; stop = e0 - pos * risk; ti = T[t + 1]; be = False
                    ev.append((t, "ENTERED", (pos, e0, stop, risk)))
            elif 7 <= nxt.hour <= 20:
                ev.append((t, "ENTRY_NOW", d))

    mo_now = month_of(T[last] + pd.Timedelta(hours=1))
    status = "ポジションなし" if pos == 0 else f"{side_of(pos)} {e0:,.2f} / 損切り {stop:,.2f}" + ("（建値に移動済み）" if be else "")
    print(f"{jst(T[last])}の足まで確定（終値 {C[last]:,.2f}） / 今月 {month_pnl.get(mo_now, 0):+.2f}% / {status}")
    for tr in trades[-5:]:
        print(f"  {jst(tr[0])}→{jst(tr[1])} {side_of(tr[2])} {tr[3]:,.2f}→{tr[4]:,.2f} {tr[5]} {tr[6]:+.2f}%")

    # ---- 前回判定した足より後に起きたことだけ通知（初回は最後の足だけ） ----
    prev = pd.Timestamp(open(LAST_BAR_FP).read().strip()) if os.path.exists(LAST_BAR_FP) else T[last] - pd.Timedelta(minutes=1)
    new = [e for e in ev if T[e[0]] > prev]
    msgs = []
    for t, kind, info in new:
        late = t < last
        when = f"（{jst(T[t])}の足・通知が遅れました）" if late else ""
        if kind == "ENTRY_NOW":
            r = 2 * ATR[last]; s = side_of(info)
            msgs.append(f"🔔 **{s}サイン**\n今始まった足の始値（目安 {C[last]:,.2f}）で{s}\n"
                        f"- 損切り: 約 {C[last] - info * r:,.2f}（入値から{'−' if info == 1 else '+'}{r:.2f}ドル / {r/0.1:.0f}pips）\n"
                        f"- ロット目安: {lots_for(r):.2f}（損切りで約{BALANCE*RISK:,.0f}ドルの損）\n"
                        f"- 建値に移す目安: 終値が約 {C[last] + info * r:,.2f} を{'上' if info == 1 else '下'}回ったら")
        elif kind == "ENTERED" and late:
            p, e, st, r = info
            msgs.append(f"🔔 **{side_of(p)}サインが出ていました**{when}\nルール上の入値 {e:,.2f} / 損切り {st:,.2f} / ロット目安 {lots_for(r):.2f}")
        elif kind == "BE":
            p, e = info
            msgs.append(f"🛡 **損切りを建値へ移動**{when}\n{side_of(p)}（入値 {e:,.2f}）の損切りを {e:,.2f} に移してください")
        elif kind == "EXIT_NOW":
            p, e, r = info
            msgs.append(f"✅ **決済サイン**\n{side_of(p)}（入値 {e:,.2f}）を、今始まった足の始値（目安 {C[last]:,.2f}）で決済してください\n"
                        f"- 目安の損益: {p * (C[last] - e) / r * RISK * BALANCE:+,.0f}ドル")
        elif kind == "CLOSED":
            p, why, e, x, pnl = info
            msgs.append(f"⏹ **{side_of(p)}が{why}になりました**{when}（{e:,.2f}→{x:,.2f}、目安 {pnl:+.2f}% = {pnl/100*BALANCE:+,.0f}ドル）")
        elif kind == "TARGET":
            msgs.append(f"🎯 **{info}の利益目標（+{MONTH_TARGET}%）に到達**{when}\n月末まで新しいエントリーはお休みです")

    head = f"【ゴールド】{jst(T[last])}の足が確定（終値 {C[last]:,.2f}）\n"
    tail = f"\n\nルール上の今の状態: {status}\n今月の確定損益（ルール上）: {month_pnl.get(mo_now, 0):+.2f}%"
    if test:
        notify(head + "\n📣 **テスト通知**です。サインが出るとここにコメントが届きます。" + tail, mo_now)
    elif msgs:
        notify(head + "\n" + "\n\n".join(msgs) + tail, mo_now)
    else:
        print("今回は通知なし")
    open(LAST_BAR_FP, "w").write(str(T[last]))
    save_state()

if __name__ == "__main__":
    test = os.environ.get("TEST_NOTIFY") == "true"
    loop_min = int(os.environ.get("LOOP_MINUTES", "0") or 0)
    start = time.time()
    check(test)
    while loop_min and not test:
        now = datetime.now(timezone.utc)
        nxt = now.replace(minute=5, second=0, microsecond=0)
        if nxt <= now: nxt += timedelta(hours=1)
        if (nxt.timestamp() - start) / 60 > loop_min:
            break
        time.sleep(max(nxt.timestamp() - time.time(), 0))
        try:
            check()
        except Exception as e:
            print("判定でエラー：", type(e).__name__, e)

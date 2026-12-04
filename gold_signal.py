"""ゴールド 1時間足ブレイク サイン（GitHub Actionsで1時間ごとに実行し、サインが出たらIssueのコメントで通知）

ルール（20年分の検証で決めた最終版）
- 1時間足の終値が直近20本の高値を上抜けたら買い、安値を下抜けたら売り（次の足の始値で入る）
- 入るのは UTC7〜20時（日本時間16時〜翌5時台）に始まる足だけ
- 損切り: 入値から ATR(14)×2 / 終値で損切り幅と同じだけ利益が乗ったら損切りを建値へ
- 決済: 終値が直近20本の逆側を抜けたら、次の足の始値で決済
- 月の確定利益が +0.5% に届いたら、月末まで新しく入らない
- 1回の損切りで資金の1%（資金10万ドル・1ロット=100オンス）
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
JST = timedelta(hours=9)
os.makedirs(STATE_DIR, exist_ok=True)

def gh(*a):
    return subprocess.run(["gh", *a], capture_output=True, text=True)

def notify(text, month):
    """その月のIssueにコメントして、GitHubアプリに通知する"""
    print("（通知）\n" + text)
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    fp = f"{STATE_DIR}/issue_{month.replace('-', '')}.txt"
    num = open(fp).read().strip() if os.path.exists(fp) else None
    if not num:
        r = gh("issue", "create", "--title", f"{month} ゴールド サイン通知", "--assignee", OWNER,
               "--body", f"@{OWNER} {month} のゴールド（1時間足ブレイク）のサインをコメントで届けます。\n\n"
                         "価格はDukascopyのデータです。MT4の価格とは少しずれるので、注文前にMT4で確認してください。\n※デモ口座での検証用です。")
        m = re.search(r"/issues/(\d+)", r.stdout)
        if not m:
            print("通知を作れませんでした：", r.stderr[:300]); return
        num = m.group(1); open(fp, "w").write(num)
    r = gh("issue", "comment", num, "--body", f"@{OWNER} " + text)
    if r.returncode != 0:
        print("通知できませんでした：", r.stderr[:300])

# ---- データ（直近120日の1時間足、確定した足だけ） ----
now = datetime.now(timezone.utc)
df = None
for i in range(3):
    try:
        df = duka.fetch("XAU/USD", duka.INTERVAL_HOUR_1, duka.OFFER_SIDE_BID, now - timedelta(days=120), now); break
    except Exception as e:
        print("取得やり直し…", e); time.sleep(10)
if df is None or len(df) == 0:
    print("データを取得できませんでした"); sys.exit(0)
df = df.reset_index(); df.columns = [str(c).lower() for c in df.columns]
tcol = next(c for c in df.columns if "time" in c or "date" in c or c == "index")
df.index = pd.to_datetime(df[tcol], utc=True).dt.tz_convert(None)
if "volume" in df.columns: df = df[df["volume"] > 0]
df = df[["open", "high", "low", "close"]].astype(float)
df = df[df.index <= pd.Timestamp(now.replace(tzinfo=None)) - pd.Timedelta(hours=1)]
df = df[df.index.dayofweek < 5]
if os.environ.get("TEST_DROP"): df = df.iloc[:-int(os.environ["TEST_DROP"])]
O, H, L, C = (df[c].values for c in ["open", "high", "low", "close"]); T = df.index; n = len(C)
print(f"データ: {T[0]}〜{T[-1]}（UTC・{n}本）")

pc = np.r_[C[0], C[:-1]]
ATR = pd.Series(np.maximum(H - L, np.maximum(abs(H - pc), abs(L - pc)))).ewm(alpha=1/14, adjust=False).mean().values
HH = pd.Series(H).rolling(20).max().shift(1).values; LL = pd.Series(L).rolling(20).min().shift(1).values
HOUR = T.hour.values
jst = lambda ts: (ts + JST).strftime("%m/%d %H:%M")
lots_for = lambda r: max(np.floor(BALANCE * RISK / (r * CONTRACT) * 100) / 100, 0.01)
month_of = lambda ts: ts.strftime("%Y-%m")

# ---- ルールどおりに動かして、今の状態と「最後の足で起きたこと」を求める ----
pos = 0; month_pnl = {}; trades = []; events = []
last = n - 1
for t in range(30, n):
    if pos != 0:
        ex = None
        if (pos == 1 and L[t] <= stop) or (pos == -1 and H[t] >= stop):
            ex = min(O[t], stop) if pos == 1 else max(O[t], stop); why = "建値決済" if be else "損切り"
        elif (pos == 1 and C[t] < LL[t]) or (pos == -1 and C[t] > HH[t]):
            if t + 1 < n: ex = O[t + 1]; why = "逆ブレイク決済"
            else: events.append(("EXIT", None)); continue
        elif not be and pos * (C[t] - e0) >= risk:
            stop = e0; be = True
            if t == last: events.append(("BE", None))
        if ex is not None:
            pnl = pos * (ex - e0) / risk * RISK * 100
            mo = month_of(T[t]); before = month_pnl.get(mo, 0); month_pnl[mo] = before + pnl
            trades.append((ti, T[t], pos, e0, ex, why, pnl)); pos = 0
            if t == last:
                events.append(("CLOSED", (why, ex, pnl)))
                if before < MONTH_TARGET <= month_pnl[mo]: events.append(("TARGET", None))
            if why == "逆ブレイク決済": continue
    if pos == 0:
        nxt = T[t] + pd.Timedelta(hours=1)
        if month_pnl.get(month_of(nxt), 0) >= MONTH_TARGET: continue
        d = 1 if C[t] > HH[t] else (-1 if C[t] < LL[t] else 0)
        if not d: continue
        if t + 1 < n:
            if 7 <= HOUR[t + 1] <= 20:
                pos = d; e0 = O[t + 1]; risk = 2 * ATR[t]; stop = e0 - pos * risk; ti = T[t + 1]; be = False
        elif 7 <= nxt.hour <= 20:
            events.append(("ENTRY", d))

# ---- 通知の文面 ----
mo_now = month_of(T[last] + pd.Timedelta(hours=1))
head = f"【ゴールド】{jst(T[last])}の足が確定（終値 {C[last]:,.2f}）\n"
msgs = []
for kind, info in events:
    if kind == "ENTRY":
        r = 2 * ATR[last]; side = "買い" if info == 1 else "売り"
        msgs.append(f"🔔 **{side}サイン**\n今始まった足の始値（目安 {C[last]:,.2f}）で{side}\n"
                    f"- 損切り: 約 {C[last] - info * r:,.2f}（入値から{'−' if info == 1 else '+'}{r:.2f}ドル / {r/0.1:.0f}pips）\n"
                    f"- ロット目安: {lots_for(r):.2f}（損切りで約{BALANCE*RISK:,.0f}ドルの損）\n"
                    f"- 建値に移す目安: 終値が約 {C[last] + info * r:,.2f} を{'上' if info == 1 else '下'}回ったら")
    elif kind == "BE":
        msgs.append(f"🛡 **損切りを建値へ移動**\n{'買い' if pos == 1 else '売り'}（入値 {e0:,.2f}）の損切りを {e0:,.2f} に移してください")
    elif kind == "EXIT":
        msgs.append(f"✅ **決済サイン**\n{'買い' if pos == 1 else '売り'}（入値 {e0:,.2f}）を、今始まった足の始値（目安 {C[last]:,.2f}）で決済してください\n"
                    f"- 目安の損益: {pos * (C[last] - e0) / risk * RISK * BALANCE:+,.0f}ドル")
    elif kind == "CLOSED":
        why, ex, pnl = info
        msgs.append(f"⏹ **{why}になりました**（{ex:,.2f}、目安 {pnl:+.2f}% = {pnl/100*BALANCE:+,.0f}ドル）")
    elif kind == "TARGET":
        msgs.append(f"🎯 **今月の利益目標（+{MONTH_TARGET}%）に到達**\n月末まで新しいエントリーはお休みです")

# ---- 状態の表示（ログ用） ----
print(head + f"今月の確定損益: {month_pnl.get(mo_now, 0):+.2f}% / ポジション: {'なし' if pos == 0 else ('買い' if pos == 1 else '売り') + f' {e0:,.2f} 損切り {stop:,.2f}'}")
for tr in trades[-5:]:
    print(f"  {jst(tr[0])}→{jst(tr[1])} {'買い' if tr[2] == 1 else '売り'} {tr[3]:,.2f}→{tr[4]:,.2f} {tr[5]} {tr[6]:+.2f}%")

if os.environ.get("TEST_NOTIFY") == "true":
    st = "ポジションなし" if pos == 0 else f"{'買い' if pos == 1 else '売り'} {e0:,.2f} / 損切り {stop:,.2f}" + ("（建値に移動済み）" if be else "")
    notify(head + f"\n📣 **テスト通知**です。サインが出るとここにコメントが届きます。\n\nルール上の今の状態: {st}\n今月の確定損益（ルール上）: {month_pnl.get(mo_now, 0):+.2f}%", mo_now)

# ---- 同じ足の通知を二重に送らない ----
key_fp = f"{STATE_DIR}/last_notified.txt"
key = f"{T[last]}|" + ",".join(k for k, _ in events)
prev = open(key_fp).read().strip() if os.path.exists(key_fp) else ""
if msgs and key != prev:
    pos_line = "" if pos == 0 else f"\n\n現在のポジション: {'買い' if pos == 1 else '売り'} {e0:,.2f} / 損切り {stop:,.2f}"
    notify(head + "\n" + "\n\n".join(msgs) + f"\n\n今月の確定損益（ルール上）: {month_pnl.get(mo_now, 0):+.2f}%" + pos_line, mo_now)
    open(key_fp, "w").write(key)
elif not msgs:
    print("今回は通知なし")

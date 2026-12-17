import pandas as pd
import numpy as np
import json

df = pd.read_csv('canonical_trades.csv')

# Performance normalization
gross_profit = df[df['pnl_dollars']>0]['pnl_dollars'].sum()
gross_loss = df[df['pnl_dollars']<0]['pnl_dollars'].sum()
net = df['pnl_dollars'].sum()
pf = gross_profit / abs(gross_loss) if gross_loss != 0 else float('nan')
expectancy = df['pnl_dollars'].mean()
expectancy_pct = df['pnl_pct'].mean()
# R-multiple approx: risk per trade = 1.5% of notional proxy -> use SL mean as 1R
r_mult = df['pnl_pct'] / 0.015
avg_r = r_mult.mean()
median_r = r_mult.median()

print(f"GROSS_PROFIT={gross_profit:.2f}")
print(f"GROSS_LOSS={gross_loss:.2f}")
print(f"NET={net:.2f}")
print(f"PF={pf:.3f}")
print(f"EXPECTANCY_DOLLARS={expectancy:.4f}")
print(f"EXPECTANCY_PCT={expectancy_pct:.5f}")
print(f"AVG_R={avg_r:.3f}")
print(f"MEDIAN_R={median_r:.3f}")
print(f"STD_PCT={df['pnl_pct'].std():.5f}")
print(f"SKEW={df['pnl_pct'].skew():.3f}")
print(f"KURT={df['pnl_pct'].kurtosis():.3f}")
print(f"LARGEST_WIN={df['pnl_dollars'].max():.2f}")
print(f"LARGEST_LOSS={df['pnl_dollars'].min():.2f}")

# Exit forensics
for reason in ['TP','SL','TIMEOUT']:
    sub = df[df['exit_reason']==reason]
    print(f"EXIT_{reason}_N={len(sub)} PCT={len(sub)/len(df)*100:.1f} WR={(sub['pnl_pct']>0).mean()*100:.1f} PNL={sub['pnl_dollars'].sum():.2f} EXP={sub['pnl_dollars'].mean():.4f} AVG_R={(sub['pnl_pct']/0.015).mean():.3f} DUR={sub['duration_bars'].mean():.1f}")

# Chronological blocks
for start in range(0, 419, 50):
    end = min(start+50, 419)
    sub = df.iloc[start:end]
    wr = (sub['pnl_pct']>0).mean()*100
    print(f"BLOCK_{start+1}_{end}_WR={wr:.1f}_PNL={sub['pnl_dollars'].sum():.2f}_PF={(sub[sub['pnl_dollars']>0]['pnl_dollars'].sum()/abs(sub[sub['pnl_dollars']<0]['pnl_dollars'].sum())):.2f}" if sub[sub['pnl_dollars']<0]['pnl_dollars'].sum()!=0 else f"BLOCK_{start+1}_{end}_WR={wr:.1f}_PNL={sub['pnl_dollars'].sum():.2f}")

# Long short
for d in ['long','short']:
    sub = df[df['direction']==d]
    print(f"DIR_{d.upper()}_N={len(sub)}_WR={(sub['pnl_pct']>0).mean()*100:.1f}_PNL={sub['pnl_dollars'].sum():.2f}_EXP={sub['pnl_dollars'].mean():.4f}")

# Symbol attribution top/bottom
sym = df.groupby('symbol').agg(n=('pnl_dollars','size'), pnl=('pnl_dollars','sum'), wr=('pnl_pct', lambda x: (x>0).mean()*100))
sym = sym.sort_values('pnl')
print("WORST_SYMBOLS:")
print(sym.head(5).to_string())
print("BEST_SYMBOLS:")
print(sym.tail(5).to_string())
sym.to_csv('symbol_attribution.csv')

# Save exit analysis
df.groupby('exit_reason').agg(n=('pnl_dollars','size'), pnl=('pnl_dollars','sum'), exp=('pnl_dollars','mean'), wr=('pnl_pct', lambda x: (x>0).mean())).to_csv('exit_analysis.csv')

# Compounding counterfactual: fixed stake $10 base
# Actual uses compounding capital; counterfactual fixed $10 capital per trade pnl_pct
fixed_pnl = (df['pnl_pct'] * 10).sum()
print(f"COUNTERFACTUAL_FIXED10_PNL={fixed_pnl:.2f}_VS_ACTUAL={net:.2f}")

# Bootstrap IID for expectancy CI
rng = np.random.default_rng(0)
means = [rng.choice(df['pnl_dollars'].values, size=len(df), replace=True).mean() for _ in range(2000)]
lo, hi = np.percentile(means, [2.5, 97.5])
print(f"BOOTSTRAP_EXP_MEAN={np.mean(means):.4f}_CI95=[{lo:.4f},{hi:.4f}]_P_POS={(np.array(means)>0).mean():.3f}")
with open('bootstrap_results.json','w') as f:
    json.dump({"mean": float(np.mean(means)), "ci95": [float(lo), float(hi)], "p_positive": float((np.array(means)>0).mean()), "n": 2000}, f, indent=2)

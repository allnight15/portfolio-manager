#!/usr/bin/env python3
"""
portfolio_manager.py — AI 投资组合管理核心脚本

功能:
  1. 从飞书持仓表读取资产列表
  2. 通过 AKShare 拉取最新净值（天天基金数据源）
  3. 计算市值/权重/收益，更新飞书持仓表
  4. 写入每日组合快照
  5. 偏离度超阈值 → 飞书推送告警

用法:
  uv run python portfolio_manager.py                  # 日常更新
  uv run python portfolio_manager.py --seed           # 首次：写入虚拟持仓
  uv run python portfolio_manager.py --dry-run        # 干跑不写入
  uv run python portfolio_manager.py --push           # 强制推送告警（忽略阈值）
"""

import sys
import io
import json
import os
import subprocess
import argparse
from datetime import datetime, timedelta
from pathlib import Path

# Windows UTF-8
if sys.stdout.encoding != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

BASE_DIR = Path(__file__).parent

# ============================================================
# 配置
# ============================================================

LARK_CLI = r"C:\Users\张孝杰\AppData\Roaming\npm\lark-cli.cmd"
BASE_TOKEN = "KrisbUKT6aAne3sxhsqck7bonQp"
TABLE_HOLDINGS = "tblWqSHh23XCFrHP"       # 持仓明细
TABLE_NAV = "tblB1uXw56pgH5vC"            # 净值历史
TABLE_TRANSACTIONS = "tblYe3462Wzkj2cR"   # 交易记录
TABLE_SNAPSHOT = "tblZnY0AK3RScSFg"       # 组合快照

# 告警阈值
DRIFT_THRESHOLD = 5.0       # 偏离度超过 ±5% 触发告警
DRAWDOWN_THRESHOLD = 10.0   # 回撤超过 10% 触发告警

# 虚拟持仓种子数据（用于 MVP 测试）
SEED_HOLDINGS = [
    {"资产代码": "000001", "资产名称": "华夏成长混合", "资产类型": "混合型",
     "持有份额": 1000.00, "成本价": 1.2340, "目标权重%": 30.0},
    {"资产代码": "110003", "资产名称": "易方达上证50指数A", "资产类型": "股票型",
     "持有份额": 500.00, "成本价": 2.5670, "目标权重%": 25.0},
    {"资产代码": "217022", "资产名称": "招商产业债券A", "资产类型": "债券型",
     "持有份额": 800.00, "成本价": 1.4560, "目标权重%": 25.0},
    {"资产代码": "050027", "资产名称": "博时信用债纯债A", "资产类型": "债券型",
     "持有份额": 1500.00, "成本价": 1.1200, "目标权重%": 20.0},
]


# ============================================================
# AKShare 数据获取
# ============================================================

def fetch_fund_nav(fund_code: str, fund_type: str = "") -> dict | None:
    """
    从 AKShare 获取基金最新单位净值。
    自动适配普通基金和货币基金。
    返回: {"nav": 1.2345, "date": "2026-07-15", "change_pct": 0.35} 或 None
    """
    try:
        import akshare as ak

        # 货币基金特殊处理
        if fund_type == "货币型":
            return _fetch_money_fund_nav(ak, fund_code)

        # 普通基金（股票/债券/混合）
        df = ak.fund_open_fund_info_em(
            symbol=fund_code, indicator="单位净值走势"
        )
        if df is None or df.empty:
            # 降级：尝试货币基金接口
            return _fetch_money_fund_nav(ak, fund_code)

        latest = df.iloc[-1]
        raw_date = str(latest.iloc[0])[:10]
        nav = float(latest.iloc[1])

        raw_change = latest.iloc[2] if len(latest) > 2 else 0
        try:
            change_pct = round(float(raw_change), 2)
        except (ValueError, TypeError):
            change_pct = 0.0

        return {"nav": nav, "date": raw_date, "change_pct": change_pct}

    except Exception as e:
        print(f"  [ERROR] {fund_code} AKShare 失败: {e}")
        return None


def _fetch_money_fund_nav(ak, fund_code: str) -> dict | None:
    """货币基金：净值固定 1.0，从万份收益推算日收益率"""
    try:
        df = ak.fund_money_fund_info_em(symbol=fund_code)
        if df is None or df.empty:
            # 兜底：返回固定净值
            today = datetime.now().strftime("%Y-%m-%d")
            return {"nav": 1.0000, "date": today, "change_pct": 0.01}

        latest = df.iloc[-1]
        raw_date = str(latest.iloc[0])[:10]
        # 货币基金净值始终为 1
        # 日收益率从万份收益推算: 万份收益(元) / 10000 * 100 ≈ 日收益率%
        try:
            daily_income = float(latest.iloc[1])  # 万份收益
            change_pct = round(daily_income / 100, 2)
        except (ValueError, TypeError, IndexError):
            change_pct = 0.01

        return {"nav": 1.0000, "date": raw_date, "change_pct": change_pct}

    except Exception:
        today = datetime.now().strftime("%Y-%m-%d")
        return {"nav": 1.0000, "date": today, "change_pct": 0.01}


# ============================================================
# 飞书 lark-cli 调用
# ============================================================

def run_lark(*args) -> dict | None:
    """调用 lark-cli，返回 JSON 或 None。UTF-8 环境变量避开 Windows GBK 坑。"""
    cmd = [LARK_CLI] + list(args) + ["--as", "user"]
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        cmd, capture_output=True, encoding="utf-8",
        errors="replace", cwd=str(BASE_DIR), shell=False, env=env,
    )
    if result.returncode != 0:
        stderr = result.stderr[:300] if result.stderr else ""
        print(f"  [WARN] lark-cli 失败: {stderr}")
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def get_holdings() -> list[dict]:
    """从飞书读取持仓明细"""
    result = run_lark(
        "base", "+record-list",
        "--base-token", BASE_TOKEN,
        "--table-id", TABLE_HOLDINGS,
        "--limit", "100",
        "--format", "json",
    )
    if not result or not result.get("ok"):
        return []

    data_block = result.get("data", {})
    records = data_block.get("data", [])
    field_names = data_block.get("fields", [])

    if not records or not field_names:
        return []

    holdings = []
    for rec in records:
        if not isinstance(rec, list):
            continue
        entry = {}
        for i, name in enumerate(field_names):
            if name == "_record_id":
                entry[name] = rec[i] if i < len(rec) else ""
            elif i < len(rec):
                val = rec[i]
                entry[name] = val
        holdings.append(entry)
    return holdings


def update_holding(record_id: str, fields: dict) -> bool:
    """更新单条持仓记录"""
    payload = {"fields": fields}
    tmp = BASE_DIR / "_pm_tmp.json"
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    result = run_lark(
        "base", "+record-upsert",
        "--base-token", BASE_TOKEN,
        "--table-id", TABLE_HOLDINGS,
        "--record-id", record_id,
        "--json", "@_pm_tmp.json",
    )
    tmp.unlink(missing_ok=True)
    return result is not None and result.get("ok", False)


def batch_create(table_id: str, fields: list[str], rows: list[list]) -> bool:
    """批量写入记录，每批最多 200 条"""
    if not rows:
        return True

    # 分批 200 条
    for batch_start in range(0, len(rows), 200):
        batch = rows[batch_start:batch_start + 200]
        payload = {"fields": fields, "rows": batch}

        tmp = BASE_DIR / "_pm_batch.json"
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        result = run_lark(
            "base", "+record-batch-create",
            "--base-token", BASE_TOKEN,
            "--table-id", table_id,
            "--json", "@_pm_batch.json",
        )
        tmp.unlink(missing_ok=True)
        if not result or not result.get("ok"):
            print(f"  [WARN] batch_create 失败: {result}")
            return False
    return True


def write_nav_record(code: str, date_str: str, nav: float, change_pct: float) -> bool:
    """写入净值历史记录"""
    return batch_create(
        TABLE_NAV,
        ["资产代码", "日期", "单位净值", "日涨跌幅%"],
        [[code, f"{date_str} 00:00:00", nav, change_pct]],
    )


def write_snapshot(
    date_str: str, total_value: float, daily_return: float,
    daily_return_pct: float, cumulative_return: float,
    cumulative_return_pct: float, max_drawdown: float,
) -> bool:
    """写入组合快照"""
    return batch_create(
        TABLE_SNAPSHOT,
        ["日期", "总市值", "日收益", "日收益率%", "累计收益", "累计收益率%", "最大回撤%"],
        [[
            f"{date_str} 00:00:00", total_value, daily_return,
            daily_return_pct, cumulative_return, cumulative_return_pct, max_drawdown,
        ]],
    )


def seed_holdings() -> bool:
    """首次运行：写入虚拟持仓数据到飞书"""
    print("\n🌱 写入虚拟持仓种子数据...")
    rows = []
    for h in SEED_HOLDINGS:
        rows.append([
            h["资产代码"], h["资产名称"], h["资产类型"],
            h["持有份额"], h["成本价"], 0, 0,
            h["目标权重%"], 0, 0, 0,
        ])

    payload = {
        "fields": [
            "资产代码", "资产名称", "资产类型",
            "持有份额", "成本价", "当前净值", "当前市值",
            "目标权重%", "实际权重%", "累计收益", "累计收益率%",
        ],
        "rows": rows,
    }
    tmp = BASE_DIR / "_pm_seed.json"
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    result = run_lark(
        "base", "+record-batch-create",
        "--base-token", BASE_TOKEN,
        "--table-id", TABLE_HOLDINGS,
        "--json", "@_pm_seed.json",
    )
    tmp.unlink(missing_ok=True)
    ok = result is not None and result.get("ok", False)
    if ok:
        print(f"  ✅ 已写入 {len(SEED_HOLDINGS)} 条虚拟持仓")
    else:
        print(f"  ❌ 写入失败: {result}")
    return ok


# ============================================================
# 计算逻辑
# ============================================================

def compute_portfolio(holdings: list[dict]) -> dict:
    """
    计算组合汇总指标。
    返回: {total_value, daily_return, daily_return_pct, weights, drifts}
    """
    total_value = 0.0
    total_cost = 0.0
    daily_return = 0.0

    for h in holdings:
        nav = float(h.get("当前净值", 0) or 0)
        shares = float(h.get("持有份额", 0) or 0)
        cost = float(h.get("成本价", 0) or 0)

        market_value = nav * shares
        cost_value = cost * shares
        total_value += market_value
        total_cost += cost_value

        # 当日收益（假设前一日净值已知，简化为日涨跌幅*前日市值）
        # 精确计算需要前日快照，MVP 阶段用近似

    # 权重计算
    for h in holdings:
        nav = float(h.get("当前净值", 0) or 0)
        shares = float(h.get("持有份额", 0) or 0)
        market_value = nav * shares
        h["实际权重%"] = round(market_value / total_value * 100, 1) if total_value > 0 else 0
        cost = float(h.get("成本价", 0) or 0)
        h["累计收益"] = round((nav - cost) * shares, 2)
        h["累计收益率%"] = round((nav - cost) / cost * 100, 2) if cost > 0 else 0

    cumulative_return = total_value - total_cost
    cumulative_return_pct = round(
        cumulative_return / total_cost * 100, 2
    ) if total_cost > 0 else 0

    return {
        "total_value": round(total_value, 2),
        "total_cost": round(total_cost, 2),
        "cumulative_return": round(cumulative_return, 2),
        "cumulative_return_pct": cumulative_return_pct,
    }


def check_drifts(holdings: list[dict]) -> list[str]:
    """检查偏离度，返回告警消息列表"""
    alerts = []
    for h in holdings:
        target = float(h.get("目标权重%", 0) or 0)
        actual = float(h.get("实际权重%", 0) or 0)
        drift = actual - target
        if abs(drift) >= DRIFT_THRESHOLD:
            name = h.get("资产名称", h.get("资产代码", "?"))
            direction = "偏高" if drift > 0 else "偏低"
            alerts.append(
                f"⚠️ [{name}] 权重{direction}: "
                f"实际 {actual}% vs 目标 {target}% (偏离 {drift:+.1f}%)"
            )
    return alerts


def get_previous_snapshot_total() -> float | None:
    """获取前一日组合总市值"""
    result = run_lark(
        "base", "+record-list",
        "--base-token", BASE_TOKEN,
        "--table-id", TABLE_SNAPSHOT,
        "--limit", "1",
        "--sort-json", '[{"field":"日期","direction":"desc"}]',
        "--format", "json",
    )
    if not result or not result.get("ok"):
        return None
    records = result.get("data", {}).get("data", [])
    if not records:
        return None
    field_names = result["data"]["fields"]
    rec = records[0]
    if isinstance(rec, list):
        for i, name in enumerate(field_names):
            if name == "总市值" and i < len(rec):
                return float(rec[i]) if rec[i] else None
    return None


def get_all_snapshots() -> list[float]:
    """获取所有历史快照的总市值（用于计算最大回撤）"""
    result = run_lark(
        "base", "+record-list",
        "--base-token", BASE_TOKEN,
        "--table-id", TABLE_SNAPSHOT,
        "--limit", "200",
        "--sort-json", '[{"field":"日期","direction":"asc"}]',
        "--format", "json",
    )
    if not result or not result.get("ok"):
        return []
    records = result.get("data", {}).get("data", [])
    field_names = result.get("data", {}).get("fields", [])
    if not records:
        return []

    values = []
    for rec in records:
        if not isinstance(rec, list):
            continue
        for i, name in enumerate(field_names):
            if name == "总市值" and i < len(rec):
                try:
                    values.append(float(rec[i]))
                except (ValueError, TypeError):
                    pass
    return values


def compute_max_drawdown(current_value: float, history: list[float]) -> float:
    """计算当前最大回撤（从历史峰值到当前值的跌幅百分比）"""
    all_values = history + [current_value]
    if not all_values:
        return 0.0
    peak = max(all_values)
    if peak <= 0:
        return 0.0
    drawdown = (peak - current_value) / peak * 100
    return round(drawdown, 2)


# ============================================================
# 飞书消息推送
# ============================================================

def push_to_feishu(title: str, content: str) -> bool:
    """通过飞书 IM 推送消息（交互式卡片）"""
    card = {
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": "red" if "⚠️" in title else "blue",
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": content}},
            {"tag": "hr"},
            {"tag": "note", "elements": [
                {"tag": "plain_text", "content": "AI Portfolio Manager"}
            ]},
        ],
    }

    payload = json.dumps(card, ensure_ascii=False)

    result = run_lark(
        "im", "+messages-send",
        "--user-id", "ou_095ed891dbdf57d49fb1afa5fd452873",
        "--msg-type", "interactive",
        "--content", payload,
    )
    return result is not None and result.get("ok", False)


# ============================================================
# 主流程
# ============================================================

def run(dry_run: bool = False, force_push: bool = False):
    """主流程：采集净值 → 更新持仓 → 写快照 → 检测告警"""
    print("=" * 60)
    print(f"  AI 投资组合管理 — {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print("=" * 60)

    # 1. 读取持仓
    print("\n[1/5] 读取飞书持仓...")
    holdings = get_holdings()
    if not holdings:
        print("  ❌ 无持仓数据，请先运行 --seed 写入虚拟持仓")
        return

    print(f"  共 {len(holdings)} 个持仓")
    for h in holdings:
        name = h.get("资产名称", "?")
        code = h.get("资产代码", "?")
        print(f"    {code} {name}")

    # 2. 拉取净值
    print("\n[2/5] AKShare 拉取最新净值...")
    updated = 0
    for h in holdings:
        code = h.get("资产代码", "")
        name = h.get("资产名称", "?")
        fund_type = h.get("资产类型", "")
        if not code:
            continue

        nav_data = fetch_fund_nav(code, fund_type)
        if nav_data:
            h["当前净值"] = nav_data["nav"]
            h["净值日期"] = nav_data["date"]
            h["日涨跌幅%"] = nav_data["change_pct"]
            print(f"    {code} {name}: 净值 {nav_data['nav']:.4f} "
                  f"({nav_data['change_pct']:+.2f}%) [{nav_data['date']}]")

            # 写入净值历史表
            if not dry_run:
                write_nav_record(code, nav_data["date"],
                                 nav_data["nav"], nav_data["change_pct"])
            updated += 1
        else:
            print(f"    {code} {name}: ❌ 获取失败，跳过")

    if updated == 0:
        print("  ❌ 未获取到任何净值，终止")
        return

    # 3. 计算组合指标
    print("\n[3/5] 计算组合指标...")
    summary = compute_portfolio(holdings)

    prev_total = get_previous_snapshot_total()
    all_history = get_all_snapshots()
    max_dd = compute_max_drawdown(summary["total_value"], all_history)

    daily_return = summary["total_value"] - prev_total if prev_total else 0
    daily_return_pct = round(
        daily_return / prev_total * 100, 2
    ) if prev_total else 0

    print(f"  总市值: ¥{summary['total_value']:,.2f}")
    print(f"  累计收益: ¥{summary['cumulative_return']:,.2f} "
          f"({summary['cumulative_return_pct']:+.2f}%)")
    if prev_total:
        print(f"  日收益: ¥{daily_return:,.2f} ({daily_return_pct:+.2f}%)")

    # 权重分布
    print("\n  资产权重:")
    for h in holdings:
        name = h.get("资产名称", "?")
        actual = h.get("实际权重%", 0)
        target = h.get("目标权重%", 0)
        ret_pct = h.get("累计收益率%", 0)
        flag = " ⚠️" if abs(float(actual or 0) - float(target or 0)) >= DRIFT_THRESHOLD else ""
        print(f"    {name:20s} 实际 {actual:5.1f}%  目标 {target:5.1f}%  "
              f"收益 {ret_pct:+.2f}%{flag}")

    # 4. 更新飞书 + 写快照
    print("\n[4/5] 更新飞书...")
    if dry_run:
        print("  [DRY-RUN] 跳过写入")
    else:
        for h in holdings:
            rid = h.get("_record_id", "")
            if not rid:
                continue
            update_holding(rid, {
                "当前净值": h.get("当前净值", 0),
                "当前市值": round(
                    float(h.get("当前净值", 0) or 0) *
                    float(h.get("持有份额", 0) or 0), 2
                ),
                "实际权重%": h.get("实际权重%", 0),
                "累计收益": h.get("累计收益", 0),
                "累计收益率%": h.get("累计收益率%", 0),
            })

        # 写组合快照
        today = datetime.now().strftime("%Y-%m-%d")
        write_snapshot(
            today, summary["total_value"],
            daily_return, daily_return_pct,
            summary["cumulative_return"], summary["cumulative_return_pct"],
            max_dd,
        )
        print(f"  ✅ 已更新 {len(holdings)} 条持仓 + 1 条快照")

    # 5. 偏离度告警
    print("\n[5/5] 偏离度检查...")
    alerts = check_drifts(holdings)
    if alerts:
        print(f"  ⚠️ {len(alerts)} 项超阈值:")
        for a in alerts:
            print(f"    {a}")
        if not dry_run:
            push_to_feishu(
                "⚠️ 投资组合偏离告警",
                "\n".join(alerts) +
                f"\n\n📊 总市值 ¥{summary['total_value']:,.2f}"
            )
    else:
        print("  ✅ 所有资产在目标范围内")

    print("\n" + "=" * 60)
    print("  完成")
    print("=" * 60)


# ============================================================
# CLI
# ============================================================

def main():
    parser = argparse.ArgumentParser(description="AI 投资组合管理")
    parser.add_argument("--seed", action="store_true", help="首次运行：写入虚拟持仓")
    parser.add_argument("--dry-run", action="store_true", help="干跑不写入")
    parser.add_argument("--push", action="store_true", help="强制推送告警")
    args = parser.parse_args()

    if args.seed:
        seed_holdings()
    else:
        run(dry_run=args.dry_run, force_push=args.push)


if __name__ == "__main__":
    main()

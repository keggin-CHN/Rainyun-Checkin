"""
自动积分续费任务入口（供 GitHub Actions 调用）
从环境变量读取凭据，不在代码中硬编码任何敏感信息。
"""
import logging
import os
import sys

from server_manager import ServerManager, notify_send


def _as_bool(value: str, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    label = os.environ.get("ACCOUNT_LABEL", "默认账号").strip() or "默认账号"
    api_key = os.environ.get("RAINYUN_API_KEY", "").strip()
    notify_on_noop = _as_bool(os.environ.get("NOTIFY_ON_NOOP", "true"), default=True)
    dry_run = _as_bool(os.environ.get("DRY_RUN", "false"), default=False)

    if not api_key:
        print(f"缺少 {label} 对应的 API Key Secret，请在仓库 Secrets 中配置")
        return 1

    manager = ServerManager(api_key)
    result = manager.check_and_renew(dry_run=dry_run)
    report = f"👤 账号: {label}\n" + manager.generate_report(result)

    should_notify = notify_on_noop
    if result["renewed"]:
        title = f"🎉 [{label}] 雨云续费成功 - {len(result['renewed'])} 台服务器"
        should_notify = True
    elif result["errors"]:
        title = f"❌ [{label}] 雨云续费异常"
        should_notify = True
    elif result["points_warning"]:
        title = f"🚨 [{label}] 雨云积分预警"
        should_notify = True
    elif result["warnings"]:
        title = f"⚠️ [{label}] 雨云服务器状态警告"
        should_notify = True
    elif not result["servers"]:
        title = f"⚠️ [{label}] 未检测到游戏云服务器"
        should_notify = True
    else:
        title = f"📊 [{label}] 续费检查完成（未续费）"
        report += "\n\nℹ️ 未到续费阈值，本次未续费"

    print(report)

    if dry_run:
        print(f"[DRY_RUN] 跳过发送通知: {title}")
    elif should_notify:
        logging.info("正在发送续费通知...")
        notify_send(title, report)
        logging.info("续费通知已发送")
    else:
        logging.info("未触发续费且无异常，本次不推送通知（可通过 NOTIFY_ON_NOOP=true 开启）")

    if result["errors"] or not result["servers"]:
        print(f"❌ [{label}] 存在错误或未查到服务器，标记任务失败")
        return 1

    print(f"✅ [{label}] 检查完成: {len(result['servers'])} 台服务器，续费 {len(result['renewed'])} 台")
    return 0


if __name__ == "__main__":
    sys.exit(main())

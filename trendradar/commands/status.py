# coding=utf-8
"""调度状态查看命令"""

from typing import Dict

from trendradar import __version__
from trendradar.core.jev_config import JevSettings, diagnosis
from trendradar.core.ai_routing_config import AIRoutingSettings, diagnosis as routing_diagnosis
from trendradar.context import AppContext


def handle_status_commands(config: Dict) -> None:
    """显示当前调度状态"""
    ctx = AppContext(config)

    print("=" * 60)
    print(f"TrendRadar v{__version__} Schedule status")
    _, jev_detail = diagnosis(JevSettings.from_mapping(config.get("JEV")))
    print(f"Jev decisions: {jev_detail}")
    _, routing_detail = routing_diagnosis(AIRoutingSettings.from_mapping(config.get("AI_ROUTING")))
    print(f"AI model routing: {routing_detail}")
    print("=" * 60)

    try:
        scheduler = ctx.create_scheduler()
        schedule = scheduler.resolve()

        now = ctx.get_time()
        date_str = ctx.format_date()

        print(f"\n⏰ Current time: {now.strftime('%Y-%m-%d %H:%M:%S')} ({ctx.timezone})")
        print(f"📅 Current date: {date_str}")

        print(f"\n📋 Schedule details:")
        print(f"  Day plan: {schedule.day_plan}")
        if schedule.period_key:
            print(f"  Current period: {schedule.period_name or schedule.period_key} ({schedule.period_key})")
        else:
            print(f"  Current period: none (using defaults)")

        ws_cfg = config.get("WEB_SEARCH", {}) or {}
        ws_enabled = bool(ws_cfg.get("ENABLED", False))

        print(f"\n🔧 Enabled actions:")
        print(f"  Collect data: {'✅ Yes' if schedule.collect else '❌ No'}")
        if ws_enabled:
            will_search = schedule.collect if schedule.search is None else bool(schedule.search)
            follow_hint = " (follows collection)" if schedule.search is None else ""
            search_file = schedule.search_file or ws_cfg.get("QUERIES_FILE") or "config/search_queries.txt"
            print(f"  Web search: {'✅ Yes' if will_search else '❌ No'}{follow_hint} (query file: {search_file})")
        print(f"  AI analysis:  {'✅ Yes' if schedule.analyze else '❌ No'}")
        print(f"  Send notifications: {'✅ Yes' if schedule.push else '❌ No'}")
        print(f"  Report mode: {schedule.report_mode}")
        print(f"  AI mode:  {schedule.ai_mode}")

        if schedule.period_key:
            print(f"\n🔁 Run-once controls:")
            if schedule.once_analyze:
                already_analyzed = scheduler.already_executed(schedule.period_key, "analyze", date_str)
                print(f"  AI analysis:  Once only {'(already run today ⚠️)' if already_analyzed else '(not yet run today ✅)'}")
            else:
                print(f"  AI analysis:  Unlimited")
            if schedule.once_push:
                already_pushed = scheduler.already_executed(schedule.period_key, "push", date_str)
                print(f"  Send notifications: Once only {'(already run today ⚠️)' if already_pushed else '(not yet run today ✅)'}")
            else:
                print(f"  Send notifications: Unlimited")
            if ws_enabled or schedule.once_search:
                if schedule.once_search:
                    already_searched = scheduler.already_executed(schedule.period_key, "search", date_str)
                    print(f"  Web search: Once {'(already run today ⚠️)' if already_searched else '(pending today ✅)'}")
                else:
                    print(f"  Web search: Unlimited")

    except Exception as e:
        print(f"\n❌ Failed to retrieve schedule status: {e}")

    print("\n" + "=" * 60)

    ctx.cleanup()

"""Command-line entry point for Zotero read-only acquisition."""

import argparse
import json
import sys

from ur import desk, resync, voice


def main(argv=None):
    parser = argparse.ArgumentParser(prog="URDesk")
    demo_help = "가상 큐·원장·세션 폴더를 읽기 전용으로 열기 (status 전용)"
    parser.add_argument("--state-dir", default=argparse.SUPPRESS, help=demo_help)
    commands = parser.add_subparsers(dest="command", required=True)
    creds = commands.add_parser("cred", help="Windows 자격 증명 관리자").add_subparsers(dest="action", required=True)
    for verb in ("add", "del"):
        creds.add_parser(verb).add_argument("site_key")
    creds.add_parser("list")
    sites = commands.add_parser("site", help="등록한 사이트 단건 점검").add_subparsers(dest="action", required=True)
    login = sites.add_parser("login")
    login.add_argument("site_key")
    login.add_argument("--manual-wait", type=int, default=180)
    check = sites.add_parser("check")
    check.add_argument("site_key")
    check.add_argument("url")
    command = commands.add_parser("voice")
    action = command.add_mutually_exclusive_group(required=True)
    action.add_argument("--enumerate", action="store_true")
    action.add_argument("--collect", action="store_true")
    action.add_argument("--recover", action="store_true", help="Run the URDesk full-text recovery lanes")
    command.add_argument("--dry-run", action="store_true")
    command.add_argument("--limit", type=voice.positive_int)
    command = commands.add_parser("lit")
    command.add_argument("--queue", required=True)
    command.add_argument("--dry-run", action="store_true")
    command = commands.add_parser("attach")
    command.add_argument("--dry-run", action="store_true", required=True)
    command.add_argument("--offline", action="store_true", required=True)
    command = commands.add_parser("lib")
    command.add_argument("--an", nargs="+", required=True)
    command.add_argument("--mode", choices=["auto"], default="auto")
    command = commands.add_parser("harvest", help="Collect a voice or literature queue within a time budget")
    command.add_argument("--queue", required=True, help="voice, lit, or an absolute literature CSV path")
    command.add_argument("--budget-minutes", type=float, required=True)
    command.add_argument("--dry-run", action="store_true")
    status = commands.add_parser("status", help="Read the ledgers, host cooldowns, and proxy flags")
    status.add_argument("--state-dir", default=argparse.SUPPRESS, help=demo_help)
    commands.add_parser("voice-report", aliases=["voice_report"], help="Read the final voice report")
    check = commands.add_parser("attach-check", aliases=["attach_check"], help="Check staged attachment mappings offline")
    check.add_argument("--item-key", help="개별 조회: itemKey 1건")
    check.add_argument("--doi", help="개별 조회: DOI 1건")
    command = commands.add_parser("resync", help="Relink missing ledger files by SHA-256")
    command.add_argument("--ledger", required=True)
    command.add_argument("--dry-run", action="store_true", help="Preview matches without updating the ledger")
    options = vars(parser.parse_args(argv))
    action = options.pop("command")
    if "state_dir" in options and action != "status":
        parser.error("--state-dir 데모에서는 status만 사용할 수 있습니다.")
    if action in ("cred", "site"):
        try:
            from ur import credstore
            if action == "cred":
                result = credstore.cli(options["action"], options.get("site_key"))
            elif options["action"] == "login":
                from ur.siteauth import ensure_session
                result = ensure_session(options["site_key"], manual_wait=options["manual_wait"])
            else:
                from ur.siteladder import check_resource
                result = check_resource(options["site_key"], options["url"])
        except (OSError, RuntimeError, ValueError, KeyError):
            print("URDesk: 계정 또는 사이트 설정을 확인하세요.", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 2 if isinstance(result, dict) and result.get("status") in ("LOGIN_NEEDED", "DENIED", "UNKNOWN", "RATE_LIMIT") else 0
    shared = {"harvest": desk.harvest, "status": desk.status, "voice-report": desk.voice_report,
              "attach-check": desk.attach_check, "resync": resync.run}
    if action.replace("_", "-") in shared:
        try:
            result = shared[action.replace("_", "-")](options)
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            print(json.dumps({"error": str(error)}, ensure_ascii=True), file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=True))
        return 1 if result.get("failed") else result.get("exit", 0)
    if action == "voice" and not options["enumerate"] and options["limit"] is not None:
        parser.error("--limit is available only with --enumerate")
    functions = {"voice": voice.run, "lit": voice.lit, "attach": voice.attach, "lib": voice.library}
    try:
        result = functions[action](options)
    except (OSError, RuntimeError, ValueError) as error:
        result = voice.error_result(action, error)
    print(json.dumps(result, ensure_ascii=True))
    print(f"REMAINING={result['remaining'] if result['remaining'] is not None else 'UNKNOWN'}")
    print(f"REPORT {result['report']}")
    print(f"EXIT {result['exit']}")
    return result["exit"]


if __name__ == "__main__":
    raise SystemExit(main())

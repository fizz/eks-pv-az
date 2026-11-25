"""Command line: python -m pvaz {detect,relocate,heal} ..."""

import argparse
import json
import sys

from pvaz import __version__, heal, relocate
from pvaz.detect import detect, read_state, render
from pvaz.ec2 import Ec2
from pvaz.executor import CommandError, SubprocessExecutor
from pvaz.kube import Kube
from pvaz.owners import Refusal
from pvaz.relocate import Relocation


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--context", help="kube context to use (default: the current context)")
    common.add_argument("--region", help="AWS region of the volumes (default: the aws CLI's region)")
    common.add_argument("--output", choices=("text", "json"), default="text")
    common.add_argument("--report", metavar="FILE", help="also write the JSON report to FILE")

    parser = argparse.ArgumentParser(prog="pvaz", description="Find and move EBS volumes stranded in a zone.")
    parser.add_argument("--version", action="version", version=__version__)
    modes = parser.add_subparsers(dest="mode", required=True)

    detect_mode = modes.add_parser("detect", parents=[common], help="report stranded volumes (read-only)")
    detect_mode.add_argument("--namespace", help="only this namespace")

    relocate_mode = modes.add_parser("relocate", parents=[common], help="move the volume of one claim")
    relocate_mode.add_argument("--namespace", required=True)
    relocate_mode.add_argument("--pvc", required=True)
    relocate_mode.add_argument("--to", metavar="ZONE")
    relocate_mode.add_argument("--apply", action="store_true")
    relocate_mode.add_argument("--timeout", type=int, default=1800)

    heal_mode = modes.add_parser("heal", parents=[common], help="relocate every stranded volume")
    heal_mode.add_argument("--namespace", help="only this namespace")
    heal_mode.add_argument("--apply", action="store_true")
    heal_mode.add_argument("--timeout", type=int, default=1800)
    return parser


def _emit(args, report, text, out):
    if args.report:
        with open(args.report, "w") as handle:
            json.dump(report, handle, indent=2, sort_keys=True)
    if args.output == "json":
        out.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    else:
        out.write(text)


def _relocate(args, kube, ec2, clock, out):
    try:
        relocation = Relocation.plan(kube, ec2, args.namespace, args.pvc, to=args.to, clock=clock,
                                     timeout=args.timeout)
    except Refusal as exc:
        report = relocate.refusal_report(args.namespace, args.pvc, str(exc))
    else:
        report = relocation.run(apply=args.apply)
    _emit(args, report, relocate.render(report), out)
    return 0 if report["result"] in ("planned", "done") else 1


def main(argv=None, executor=None, out=sys.stdout, clock=None):
    args = build_parser().parse_args(argv)
    executor = executor or SubprocessExecutor()
    kube = Kube(executor, context=args.context)
    ec2 = Ec2(executor, region=args.region)
    try:
        if args.mode == "detect":
            report = detect(read_state(kube), namespace=args.namespace)
            _emit(args, report, render(report), out)
            return 0
        if args.mode == "relocate":
            return _relocate(args, kube, ec2, clock, out)
        if args.mode == "heal":
            report = heal.heal(kube, ec2, apply=args.apply, namespace=args.namespace, clock=clock,
                               timeout=args.timeout)
            _emit(args, report, heal.render(report), out)
            return 0 if heal.ok(report) else 1
    except CommandError as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 1
    return 2

"""File-only interface. Never overwrite an existing output."""
import argparse
import json
from pathlib import Path
import sys

from . import (build_incident_candidate, explain, export, reconstruct, resolve_entities,
               review, validate_incident, verify_evidence, from_vnext)
from .demo import demonstrate
from .identity import check, encode


def local(name: str) -> Path:
    path = Path(name)
    check(not name.startswith(("\\", "//")) and ".." not in path.parts and
          ":" not in name[len(path.drive):] and not path.is_reserved(), "invalid local path")
    check(not any(p.is_symlink() or p.is_junction() for p in (path,*path.parents)), "link rejected")
    return path


def unique(pairs):
    obj = dict(pairs)
    check(len(obj) == len(pairs), "duplicate JSON key")
    return obj


def read(name: str):
    path = local(name)
    check(path.is_file() and path.stat().st_size <= 48000000, "missing or excessive input")
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique,
                      parse_constant=lambda _: check(False, "invalid number"))


def write(path: Path, text: str):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        out.write(text + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Филин · локальная проверка кандидатов")
    commands = parser.add_subparsers(dest="command", required=True)
    ops = {"validate":"Проверить пакет или карточку", "resolve":"Разрешить идентификаторы",
           "reconstruct":"Построить последовательности", "build":"Создать или обновить карточку",
           "explain":"Показать разделы", "verify":"Сверить первичные записи", "review":"Применить решение",
           "export":"Выгрузить представление", "demo":"Проверить S01–S20 и записать выбранные примеры",
           "adapt":"Преобразовать массив объектов vNext"}
    for op, help_text in ops.items():
        cmd = commands.add_parser(op, help=help_text, description=help_text)
        if op != "demo":
            cmd.add_argument("input", help="Локальный JSON")
        if op not in ("validate","verify"):
            cmd.add_argument("-o","--output",required=True,help="Новый файл или новый каталог demo")
        if op == "demo":
            cmd.add_argument("--cases", nargs="+", type=int, default=[10,13,20])
        if op == "review":
            cmd.add_argument("--decision",required=True)
        if op == "build":
            cmd.add_argument("--previous")
        if op == "adapt":
            cmd.add_argument("--case",required=True)
            cmd.add_argument("--as-of",required=True)
        if op == "verify":
            cmd.add_argument("--artifacts",help="JSON с записями в hex по ID события")
        if op == "export":
            cmd.add_argument("--format",choices=["html","md","json"],required=True)
            cmd.add_argument("--mode",choices=["internal","reduced","external"],default="internal")
    args = parser.parse_args()
    op = args.command
    if op == "demo":
        folder = local(args.output)
        check(set(args.cases) <= set(range(1,21)), "invalid scenario")
        cases = [demonstrate(n) for n in range(1,21)]
        folder.mkdir()
        for n in sorted(set(args.cases)):
            card = cases[n-1][0]
            key = card["incident_id"]
            write(folder/(key+".input.json"), encode(card["inputs"][0]))
            for fmt in ("json","md","html"):
                write(folder/(key+"."+fmt),export(card,fmt))
        write(folder/"checks.json",json.dumps([r for _,r in cases],ensure_ascii=False,indent=2))
        print("PASS 20/20")
        return 0
    data = read(args.input)
    if op == "validate":
        if data.get("schema_version")=="incident_card_v1":
            validate_incident(data)
        else:
            reconstruct(data)
        print("PASS")
        return 0
    if op == "verify":
        artifacts = read(args.artifacts) if args.artifacts else {}
        status = verify_evidence(data,{k:bytes.fromhex(v) for k,v in artifacts.items()})
        print(status)
        return 0 if status=="VERIFIED" else 2 if status=="INCONSISTENT" else 3
    if op == "adapt":
        result = from_vnext(data,args.case,args.as_of)
        reconstruct(result)
    elif op == "build":
        result = build_incident_candidate(data,read(args.previous) if args.previous else None)
    elif op == "review":
        result = review(data,read(args.decision))
    elif op == "export":
        result = export(data,args.format,args.mode)
    else:
        result = {"resolve":resolve_entities,"reconstruct":reconstruct,"explain":explain}[op](data)
    write(local(args.output),result if isinstance(result,str) else encode(result))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError, RecursionError, IndexError) as error:
        print("Ошибка:",ascii(str(error)[:200]),file=sys.stderr)
        sys.exit(2)

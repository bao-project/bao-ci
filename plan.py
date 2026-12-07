#!/bin/python3

# SPDX-License-Identifier: Apache-2.0
# Copyright (c) Bao Project and Contributors. All rights reserved

"""
Work out which platforms a change has to be built and tested on.

A change is the set of files that differ from a base revision, the working
tree included. Each file is placed in three steps, the first that says
something wins:

  1. the project's rules (--rule), for what only the project knows, such as
     how its tests are arranged;
  2. the build system: "make platform-info" prints, for one platform, the
     folders its sources are taken from and the makefiles read to build it,
     and a file in one of those selects the platform;
  3. the project's fallbacks (--fallback), for files no build takes directly.

A file nothing places selects every platform, so a mistake here costs time
and never coverage.

A rule is PATTERN=EFFECT. The pattern is a path where * stands for part of a
name, ** for any number of folders, and {platform} or {arch} for a name that
selects that platform, or the platforms of that architecture. Without one of
the two, the rule is about all platforms. The effect says what the selected
platforms need: "build" (built and tested), "tests" (only tested) or "none".

Some platforms are the base ones: the few built on every change that touches
them, in each of their variants (--variants). The build system is asked about
each variant, so a file only some of them take selects only those. With
--scope base the plan keeps to the base platforms, except for a file none of
them takes, which still gets the platforms it is built into; the default is
every platform the change touches, the others built once, as they are by
default.

The idea of planning the work from the changed files comes from Zephyr's
scripts/ci/test_plan.py.
"""

import argparse
import itertools
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

EVERYTHING = "everything"

# Of the JSON the plan is printed as, which SCHEMA describes.
VERSION = 1

# Files that are read, not built or run.
PROSE = (".md", ".txt", ".rst")
PROSE_FILES = ("LICENSE", "CONTRIBUTORS", "AUTHORS", ".gitignore", ".gitlint")

EFFECTS = ("build", "tests", "none")

# JSON Schema of the plan printed with --json. Printed with --schema.
SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Plan",
    "description": "What a change has to be built and tested on.",
    "type": "object",
    "required": ["version", "builds", "tests", "reasons"],
    "additionalProperties": False,
    "properties": {
        "version": {
            "description": "Version of this format, changed with the meaning of a field.",
            "const": 1,
        },
        "builds": {
            "description": "The builds to make: a platform and its make variables.",
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "platform", "arch", "vars"],
                "additionalProperties": False,
                "properties": {
                    "name": {
                        "description": "The build for a person, unique in the plan.",
                        "type": "string",
                    },
                    "platform": {"type": "string"},
                    "arch": {"type": "string"},
                    "vars": {
                        "description": "Make variables to build it with, besides PLATFORM.",
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                    },
                },
            },
        },
        "tests": {
            "description": "The platforms to run the tests on.",
            "type": "array",
            "items": {
                "type": "object",
                "required": ["platform", "arch", "kind"],
                "additionalProperties": False,
                "properties": {
                    "platform": {"type": "string"},
                    "arch": {"type": "string"},
                    "kind": {
                        "description": "Where the platform runs.",
                        "enum": ["emulator", "board"],
                    },
                },
            },
        },
        "reasons": {
            "description": "What each changed file selected and why.",
            "type": "array",
            "items": {
                "type": "object",
                "required": ["file", "everything", "selects", "effect", "why"],
                "additionalProperties": False,
                "properties": {
                    "file": {
                        "description": "Path from the top of the project.",
                        "type": "string",
                    },
                    "everything": {
                        "description": "The file selects every build. Then selects is empty.",
                        "type": "boolean",
                    },
                    "selects": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["platform", "builds", "total"],
                            "additionalProperties": False,
                            "properties": {
                                "platform": {"type": "string"},
                                "builds": {
                                    "description": "How many of them the file selects.",
                                    "type": "integer",
                                    "minimum": 1,
                                },
                                "total": {
                                    "description": "How many builds the platform has.",
                                    "type": "integer",
                                    "minimum": 1,
                                },
                            },
                        },
                    },
                    "effect": {
                        "description": "What the selected platforms need.",
                        "enum": ["build", "tests", "none"],
                    },
                    "why": {"type": "string"},
                },
            },
        },
    },
}


def top():
    """The top of the project the script is run in."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        sys.exit("plan: not in a git repository")
    return result.stdout.strip()


ROOT = top()


def git(*args):
    """Output lines of a git command run at the top of the project."""
    result = subprocess.run(
        ["git", "-C", ROOT, *args], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        sys.exit(f"git {' '.join(args)}: {result.stderr.strip()}")
    return [line for line in result.stdout.splitlines() if line]


def changed_files(base):
    """Files that differ from where this branch left base, committed or not."""
    fork = git("merge-base", base, "HEAD")[0]
    return sorted(
        set(git("diff", "--name-only", "--no-renames", fork))
        | set(git("ls-files", "--others", "--exclude-standard"))
    )


def real(path):
    """A path of the project with its links followed, still relative to the top."""
    return os.path.relpath(os.path.realpath(os.path.join(ROOT, path)), ROOT)


def sources(src_dirs):
    """The folders and linked files a platform is built from, links followed.

    Some platforms are another one built differently, and take its files
    through links: a change to the file linked to is a change to both.
    """
    folders, files = set(), set()
    for src_dir in src_dirs:
        folders.add(real(src_dir))
        full = os.path.join(ROOT, src_dir)
        for entry in os.listdir(full) if os.path.isdir(full) else []:
            if os.path.islink(os.path.join(full, entry)):
                files.add(real(os.path.join(src_dir, entry)))
    return folders, files


def platform_info(platform, make_args, variant, base):
    """What the build system says about one build of a platform."""
    result = subprocess.run(
        ["make", "-s", "--no-print-directory", "-C", ROOT,
         f"PLATFORM={platform}", *make_args,
         *(f"{variable}={value}" for variable, value in variant.items()), "platform-info"],
        capture_output=True, text=True, check=False,
        env={**os.environ, "MAKEFLAGS": ""},
    )
    if result.returncode != 0:
        sys.exit(f"make platform-info failed for {platform}:\n{result.stderr.strip()}")
    info = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    return {
        "name": platform,
        "vars": variant,
        "base": base,
        "arch": info.get("arch", "").strip(),
        "sources": sources(info.get("src_dirs", "").split()),
        "makefiles": set(info.get("makefiles", "").split()),
    }


def load_builds(names, make_args, variants):
    """Every build of every platform, described by the build system.

    A base platform has one build for each combination of its variants, any
    other platform a single one. Without base platforms, all count as base.
    """
    base = {}
    for text in variants:
        platforms, options = parse_variants(text, set(names))
        base.update({platform: options for platform in platforms})
    wanted = [
        (name, variant, name in base or not base)
        for name in sorted(names) for variant in combinations(base.get(name, {}))
    ]
    with ThreadPoolExecutor(max_workers=os.cpu_count()) as pool:
        return list(pool.map(lambda build: platform_info(build[0], make_args, *build[1:]), wanted))


def compile_pattern(pattern):
    """A regular expression for a rule's pattern."""
    expression = ""
    for token in re.split(r"(\*\*/|\*\*|\*|\{platform\}|\{arch\})", pattern):
        expression += {
            "**/": "(?:.*/)?",
            "**": ".*",
            "*": "[^/]*",
            "{platform}": "(?P<platform>[^/]+?)",
            "{arch}": "(?P<arch>[^/]+?)",
        }.get(token, re.escape(token))
    return re.compile(expression + r"\Z")


def parse_rule(text):
    """(pattern, effect) from PATTERN=EFFECT."""
    pattern, _, effect = text.rpartition("=")
    if not pattern or effect not in EFFECTS:
        sys.exit(f"plan: bad rule '{text}': expected PATTERN=EFFECT, EFFECT one of {EFFECTS}")
    return compile_pattern(pattern), effect


def apply_rules(path, rules, builds):
    """(builds, effect) of the first rule that places a file, or None."""
    for pattern, effect in rules:
        match = pattern.match(path)
        if not match:
            continue
        named = match.groupdict()
        if "platform" in named:
            selected = {i for i, b in enumerate(builds) if b["name"] == named["platform"]}
        elif "arch" in named:
            selected = {i for i, b in enumerate(builds) if b["arch"] == named["arch"]}
        else:
            return EVERYTHING, effect
        if selected:
            return selected, effect
    return None


def in_sources(path, build):
    """Whether a file is one a build takes."""
    folders, files = build["sources"]
    folder = os.path.dirname(path)
    if path in files or folder in folders:
        return True
    return any(
        (folder + "/").startswith(base + "/")
        for base in files | {src + "/inc" for src in folders}
    )


def place(path, builds, rules, fallbacks):
    """(builds, effect, why) for one changed file, the builds by their position."""
    if path.endswith(PROSE) or path in PROSE_FILES:
        return set(), "none", "prose"

    placed = apply_rules(path, rules, builds)
    if placed:
        return *placed, "a rule of the project"

    selected = {
        i for i, build in enumerate(builds)
        if in_sources(path, build) or path in build["makefiles"]
    }
    if len(selected) == len(builds):
        return EVERYTHING, "build", "built into every platform"
    if selected:
        return selected, "build", "built into these"

    placed = apply_rules(path, fallbacks, builds)
    if placed:
        return *placed, "where it is in the tree"
    return EVERYTHING, "build", "cannot be placed"


def plan(files, builds, rules, fallbacks, scope):
    """Builds to make, platforms to test, and the reason for each file."""
    everything = set(range(len(builds)))
    base = {i for i in everything if builds[i]["base"]}
    to_build, to_test, reasons = set(), set(), []
    for path in files:
        selected, effect, why = place(path, builds, rules, fallbacks)
        chosen = everything if selected == EVERYTHING else selected
        if effect == "build" and scope == "base":
            # a file no base platform takes is still built somewhere
            to_build |= chosen & base or (chosen if selected != EVERYTHING else set())
        elif effect == "build":
            to_build |= chosen
        if effect in ("build", "tests"):
            to_test |= {builds[i]["name"] for i in chosen}
        if effect == "none":
            selected = set()
        reasons.append({
            "file": path,
            "everything": selected == EVERYTHING,
            "selects": [] if selected == EVERYTHING else selection(builds, selected),
            "effect": effect,
            "why": why,
        })
    return to_build, to_test, reasons


def selection(builds, selected):
    """The platforms of some builds, and how many of each platform's builds."""
    return [
        {
            "platform": name,
            "builds": sum(1 for i in selected if builds[i]["name"] == name),
            "total": sum(1 for build in builds if build["name"] == name),
        }
        for name in sorted({builds[i]["name"] for i in selected})
    ]


def parse_variants(text, names):
    """(platforms, {variable: values}) from 'PLATFORM ...: VARIABLE=a|b ...'."""
    platforms, _, settings = text.partition(":")
    unknown = set(platforms.split()) - names
    if not platforms.split() or unknown:
        sys.exit(f"plan: bad variants '{text}': unknown platforms {sorted(unknown)}")
    options = {}
    for setting in settings.split():
        variable, _, values = setting.partition("=")
        options[variable] = values.split("|")
    return platforms.split(), options


def combinations(options):
    """Each combination of a platform's variants, as make variables.

    An empty value leaves the variable out, for the project's default.
    """
    return [
        {variable: value for variable, value in zip(options, values) if value}
        for values in itertools.product(*options.values())
    ]


def label(build):
    """A build's name for a person: its platform and the variant it is."""
    settings = ", ".join(f"{variable}={value}" for variable, value in build["vars"].items())
    return f"{build['name']} ({settings})" if settings else build["name"]


def matching(pattern, names):
    """The platforms for which a file of this pattern exists in the project."""
    if not pattern:
        return set()
    expression = compile_pattern(pattern)
    found = set()
    for folder, _, files in os.walk(os.path.join(ROOT, pattern.split("*")[0].split("{")[0])):
        for entry in files:
            match = expression.match(os.path.relpath(os.path.join(folder, entry), ROOT))
            if match and match.groupdict().get("platform") in names:
                found.add(match.group("platform"))
    return found


def report(builds, tests, reasons, total):
    """The plan for a person."""
    def names(items):
        return ", ".join(items) if items else "none"

    kinds = [f"{test['platform']} [{test['kind']}]" for test in tests]
    count = {}
    for build in builds:
        count[build["platform"]] = count.get(build["platform"], 0) + 1
    built = [name if times == 1 else f"{name} x{times}" for name, times in count.items()]
    print(f"builds ({len(count)} of {total} platforms, {len(builds)} builds): {names(built)}")
    print(f"tests  ({len(tests)}): {names(kinds)}")
    if reasons:
        print("\nwhy:")
    width = max((len(reason["file"]) for reason in reasons), default=0)
    for reason in reasons:
        selects = [
            item["platform"] if item["builds"] == item["total"]
            else f"{item['platform']} ({item['builds']} of {item['total']})"
            for item in reason["selects"]
        ]
        if reason["everything"]:
            selects = EVERYTHING
        else:
            selects = names(selects) if len(selects) <= 4 else f"{len(selects)} platforms"
        effect = "" if reason["effect"] == "build" else f"{reason['effect']}, "
        print(f"  {reason['file']:<{width}}  {selects} ({effect}{reason['why']})")


def arguments():
    """The command line."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--platforms", nargs="+", default=[],
                        help="the platforms of the project")
    parser.add_argument("--build-args", nargs="*", default=[], metavar="VARIABLE=VALUE",
                        help="make variables every build needs, besides PLATFORM")
    parser.add_argument("--rule", action="append", default=[],
                        help="PATTERN=EFFECT, tried before the build system is asked")
    parser.add_argument("--fallback", action="append", default=[],
                        help="PATTERN=EFFECT, tried when no build takes the file")
    parser.add_argument("--variants", action="append", default=[],
                        help="'PLATFORM ...: VARIABLE=a|b ...': base platforms, and the "
                        "values of the make variables they are built with")
    parser.add_argument("--scope", choices=("base", "all"), default="all",
                        help="build only the base platforms, or all the change touches")
    parser.add_argument("--tested", help="pattern, with {platform}, of a file every "
                        "platform that has tests has")
    parser.add_argument("--board", help="pattern, with {platform}, of a file the platforms "
                        "tested on a physical board have; the others are emulators")
    parser.add_argument("--base", default="origin/main", help="revision to compare against")
    parser.add_argument("--files", nargs="*", help="plan for these files instead of asking git")
    parser.add_argument("--all", action="store_true", help="plan everything")
    parser.add_argument("--json", action="store_true",
                        help="print the plan as JSON (see --schema)")
    parser.add_argument("--schema", action="store_true",
                        help="print the JSON Schema of the plan and do nothing else")
    parser.add_argument("--list", choices=("builds", "tests", "emulators", "boards"),
                        help="print only these platform names")
    return parser.parse_args()


def main():
    """Print the plan for the change the arguments describe."""
    args = arguments()
    if args.schema:
        print(json.dumps(SCHEMA, indent=2))
        return
    every = load_builds(args.platforms, args.build_args, args.variants)
    arch = {build["name"]: build["arch"] for build in every}
    with_tests = matching(args.tested, set(arch))
    boards = matching(args.board, set(arch))

    if args.all:
        chosen = {i for i, build in enumerate(every) if build["base"] or args.scope == "all"}
        test_names, reasons = set(arch), []
    else:
        files = args.files if args.files is not None else changed_files(args.base)
        chosen, test_names, reasons = plan(
            files, every,
            [parse_rule(rule) for rule in args.rule],
            [parse_rule(rule) for rule in args.fallback],
            args.scope,
        )

    builds = [
        {"name": label(build), "platform": build["name"], "arch": build["arch"],
         "vars": {**dict(arg.split("=", 1) for arg in args.build_args), **build["vars"]}}
        for i, build in enumerate(every) if i in chosen
    ]
    tests = [
        {"platform": name, "arch": arch[name],
         "kind": "board" if name in boards else "emulator"}
        for name in sorted(test_names) if name in with_tests
    ]

    if args.list:
        wanted = {"emulators": "emulator", "boards": "board"}.get(args.list)
        chosen = builds if args.list == "builds" else [
            test for test in tests if wanted is None or test["kind"] == wanted
        ]
        if args.list == "builds":
            # one line for each build: the platform and the variables it is built with
            lines = [
                " ".join([build["platform"], *(f"{k}={v}" for k, v in build["vars"].items())])
                for build in builds
            ]
        else:
            lines = dict.fromkeys(item["platform"] for item in chosen)
        print("\n".join(lines))
    elif args.json:
        print(json.dumps(
            {"version": VERSION, "builds": builds, "tests": tests, "reasons": reasons}
        ))
    else:
        report(builds, tests, reasons, len(arch))


if __name__ == "__main__":
    main()

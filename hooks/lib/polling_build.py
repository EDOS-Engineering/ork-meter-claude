"""Build and test runs a background launch may be collected from.

The receipt mechanism (polling_runtime.launch) does not depend on what is
launched. What it changes does: a ``run_in_background`` launch it owns runs in
the foreground for the request window, so it must be a command that ends by
itself. ``finite`` names those, per tool, by subcommand: builds, tests and
checks. A server, a watcher, a ``run``, a publish, a push or a deploy is never
one, and anything not recognised is left native.

Only literal words are read; nothing is executed and no file is opened.
"""
import re

# Options that keep a build or test tool running, or send its result away.
ENDLESS = re.compile(r'--?(?:watch|watchAll|watch-all|serve|continuous|looponfail|follow|push)(?:=.*)?\Z')
SCRIPT = re.compile(r'(?:test|tests|build|lint|typecheck|type-check|check|compile)(?:[:._-][A-Za-z0-9:._-]*)?\Z')
MAKE_TARGET = re.compile(r'(?:all|build|test|tests|check|lint|compile|unit|integration|vet|typecheck|ci)'
                         r'(?:[._-][A-Za-z0-9._-]*)?\Z')
GRADLE_TASK = re.compile(r'(?::?(?:[A-Za-z0-9_-]+:)*)(?:clean|build|test|check|assemble|jar|classes|lint|'
                         r'compile[A-Za-z]*|[a-z][A-Za-z]*Test)\Z')
# A script or target named for something that stays up or leaves the machine.
OPEN_ENDED = re.compile(r'watch|serve|server|dev|start|deploy|publish|release|push|upload', re.I)
ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=')
PACKAGE_MANAGERS = ('npm', 'pnpm', 'yarn')
SUBCOMMANDS = {
    'cargo': {'build', 'b', 'test', 't', 'check', 'c', 'clippy', 'bench', 'doc', 'nextest'},
    'go': {'build', 'test', 'vet', 'generate'},
    'dotnet': {'build', 'test', 'restore'},
    'swift': {'build', 'test'},
}
MAVEN_GOALS = {'clean', 'validate', 'compile', 'test-compile', 'test', 'package', 'verify', 'install'}
TOOLS = set(PACKAGE_MANAGERS) | set(SUBCOMMANDS) | {'make', 'gmake', 'pytest', 'docker', 'gradle', 'gradlew',
                                                    'mvn', 'mvnw', 'xcodebuild'}


def finite(name, words):
    """True when ``words`` (scanner ``(word, literal)`` pairs, the executable
    first, ``name`` its base name) are a build or test run that ends by
    itself. False on any doubt."""
    if name not in TOOLS or not words or not all(isinstance(word, str) and literal for word, literal in words):
        return False
    args = [word for word, _ in words[1:]]
    if any(ENDLESS.match(arg) for arg in args):
        return False
    plain = [arg for arg in args if not arg.startswith('-')]
    if name in PACKAGE_MANAGERS + ('make', 'gmake', 'gradle', 'gradlew') and any(OPEN_ENDED.search(arg) for arg in plain):
        return False
    first = plain[0] if plain else None
    if name in PACKAGE_MANAGERS:
        if first in ('run', 'run-script'):
            return len(plain) >= 2 and SCRIPT.match(plain[1]) is not None
        return first in ('test', 't', 'ci', 'install', 'i') or (name != 'npm' and first is not None
                                                                 and SCRIPT.match(first) is not None)
    if name in SUBCOMMANDS:
        return first in SUBCOMMANDS[name]
    if name in ('make', 'gmake'):
        # ``-C dir`` and the like put a non-target among the plain words: left native.
        targets = [arg for arg in plain if not ASSIGNMENT.match(arg)]
        return all(MAKE_TARGET.match(target) for target in targets)
    if name == 'pytest':
        return '-f' not in args
    if name == 'docker':
        # A build that stays local: no registry output.
        if any(arg in ('-o', '--output') or arg.startswith('--output=') for arg in args):
            return False
        return first == 'build' or plain[:2] == ['buildx', 'build']
    if name in ('gradle', 'gradlew'):
        return bool(plain) and '-t' not in args and all(GRADLE_TASK.match(task) for task in plain)
    if name in ('mvn', 'mvnw'):
        return bool(plain) and all(goal in MAVEN_GOALS for goal in plain)
    if name == 'xcodebuild':
        return not any(arg.startswith('-export') for arg in args)
    return False

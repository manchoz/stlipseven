"""Shell completion script generators (bash, zsh, fish) for StlipSeven."""

from __future__ import annotations

import argparse
from dataclasses import dataclass


@dataclass(frozen=True)
class _OptionSpec:
    flags: tuple[str, ...]
    takes_value: bool
    choices: tuple[str, ...]
    help_text: str
    is_dir: bool = False
    is_file: bool = False


@dataclass(frozen=True)
class _PositionalSpec:
    dest: str
    choices: tuple[str, ...]
    help_text: str
    is_wav: bool = False


@dataclass(frozen=True)
class _SubcommandSpec:
    name: str
    help_text: str
    options: tuple[_OptionSpec, ...]
    positionals: tuple[_PositionalSpec, ...]


def _clean_help(text: str | None) -> str:
    if not text or text is argparse.SUPPRESS:
        return ""
    return " ".join(text.split())


def _collect_parser_spec(
    parser: argparse.ArgumentParser,
) -> tuple[tuple[_OptionSpec, ...], tuple[_SubcommandSpec, ...]]:
    """Introspect an argparse parser into top-level options and subcommands."""
    top_options: list[_OptionSpec] = []
    subcommand_helps: dict[str, str] = {}
    subparsers_map: dict[str, argparse.ArgumentParser] = {}

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for choice_action in getattr(action, "_choices_actions", []):
                subcommand_helps[choice_action.dest] = _clean_help(choice_action.help)
            subparsers_map.update(action.choices)
        elif action.option_strings:
            top_options.append(_action_to_option_spec(action))

    subcommands: list[_SubcommandSpec] = []
    for name, subparser in subparsers_map.items():
        opts: list[_OptionSpec] = []
        pos: list[_PositionalSpec] = []
        for action in subparser._actions:
            if action.option_strings:
                opts.append(_action_to_option_spec(action))
            elif isinstance(action, argparse._SubParsersAction):
                choices = tuple(action.choices.keys())
                pos.append(
                    _PositionalSpec(
                        dest=action.dest,
                        choices=choices,
                        help_text=_clean_help(action.help) or "subcommand",
                        is_wav=False,
                    )
                )
                seen_flags = {o.flags for o in opts}
                for nested in action.choices.values():
                    for nested_act in nested._actions:
                        if nested_act.option_strings:
                            spec = _action_to_option_spec(nested_act)
                            if spec.flags not in seen_flags:
                                opts.append(spec)
                                seen_flags.add(spec.flags)
            else:
                choices = tuple(str(c) for c in action.choices) if action.choices else ()
                pos.append(
                    _PositionalSpec(
                        dest=action.dest,
                        choices=choices,
                        help_text=_clean_help(action.help),
                        is_wav=action.dest in ("wav_file", "output_wav", "source", "backup_path"),
                    )
                )
        subcommands.append(
            _SubcommandSpec(
                name=name,
                help_text=subcommand_helps.get(name, _clean_help(subparser.description)),
                options=tuple(opts),
                positionals=tuple(pos),
            )
        )

    return tuple(top_options), tuple(subcommands)


def _action_to_option_spec(action: argparse.Action) -> _OptionSpec:
    no_value_types = (
        argparse._StoreTrueAction,
        argparse._StoreFalseAction,
        argparse._HelpAction,
        argparse._VersionAction,
        argparse._CountAction,
    )
    takes_value = not isinstance(action, no_value_types) and action.nargs != 0
    choices = tuple(str(c) for c in action.choices) if action.choices else ()
    return _OptionSpec(
        flags=tuple(action.option_strings),
        takes_value=takes_value,
        choices=choices,
        help_text=_clean_help(action.help),
        is_dir=(action.dest == "output_dir"),
        is_file=(action.dest in ("wav_file", "output_wav", "output", "source", "backup_path")),
    )


def _escape_zsh(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("'", "'\\''")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace(":", "\\:")
    )


def _escape_fish(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


def generate_bash_completion(parser: argparse.ArgumentParser) -> str:
    """Generate a bash completion script from ``parser``."""
    top_opts, subcommands = _collect_parser_spec(parser)
    sub_names = " ".join(sc.name for sc in subcommands)
    top_flags = " ".join(flag for opt in top_opts for flag in opt.flags)

    cases: list[str] = []
    for sc in subcommands:
        all_flags = " ".join(flag for opt in sc.options for flag in opt.flags)
        prev_cases: list[str] = []
        for opt in sc.options:
            if not opt.takes_value:
                continue
            pat = "|".join(opt.flags)
            if opt.choices:
                words = " ".join(opt.choices)
                body = f'COMPREPLY=( $(compgen -W "{words}" -- "$cur") ); return 0'
            elif opt.is_dir:
                body = 'COMPREPLY=( $(compgen -d -- "$cur") ); return 0'
            elif opt.is_file:
                body = 'COMPREPLY=( $(compgen -f -- "$cur") ); return 0'
            else:
                body = 'COMPREPLY=(); return 0'
            prev_cases.append(f"                {pat}) {body} ;;")

        pos_lines: list[str] = []
        if sc.positionals and sc.positionals[0].choices:
            words = " ".join(sc.positionals[0].choices)
            pos_lines.append(
                f'            if [[ $COMP_CWORD -eq 2 ]]; then\n'
                f'                COMPREPLY=( $(compgen -W "{words}" -- "$cur") )\n'
                f'                return 0\n'
                f'            fi'
            )
        elif any(p.is_wav for p in sc.positionals):
            pos_lines.append(
                '            COMPREPLY=( $(compgen -f -X \'!*.[wW][aA][vV]\' -- "$cur") $(compgen -f -X \'!*.[wW][vV]\' -- "$cur") $(compgen -d -- "$cur") )'
            )

        prev_block = ""
        if prev_cases:
            prev_block = (
                '            case "$prev" in\n'
                + "\n".join(prev_cases)
                + "\n            esac\n"
            )
        pos_block = "\n".join(pos_lines)
        if pos_block:
            pos_block = "\n" + pos_block

        cases.append(
            f'        {sc.name})\n'
            f'{prev_block}'
            f'            if [[ "$cur" == -* ]]; then\n'
            f'                COMPREPLY=( $(compgen -W "{all_flags}" -- "$cur") )\n'
            f'                return 0\n'
            f'            fi'
            f'{pos_block}\n'
            f'            return 0\n'
            f'            ;;'
        )

    cases_str = "\n".join(cases)
    return f"""# bash completion for stlipseven
_stlipseven_completions() {{
    local cur prev cmd
    cur="${{COMP_WORDS[COMP_CWORD]}}"
    prev=""
    if [[ $COMP_CWORD -gt 0 ]]; then
        prev="${{COMP_WORDS[COMP_CWORD-1]}}"
    fi

    if [[ $COMP_CWORD -eq 1 ]]; then
        if [[ "$cur" == -* ]]; then
            COMPREPLY=( $(compgen -W "{top_flags}" -- "$cur") )
        else
            COMPREPLY=( $(compgen -W "{sub_names}" -- "$cur") $(compgen -f -X '!*.[wW][aA][vV]' -- "$cur") $(compgen -d -- "$cur") )
        fi
        return 0
    fi

    cmd="${{COMP_WORDS[1]}}"
    case "$cmd" in
{cases_str}
        *)
            COMPREPLY=( $(compgen -f -- "$cur") )
            return 0
            ;;
    esac
}}

complete -F _stlipseven_completions stlipseven
"""


def generate_zsh_completion(parser: argparse.ArgumentParser) -> str:
    """Generate a zsh completion script from ``parser``."""
    top_opts, subcommands = _collect_parser_spec(parser)

    top_opt_specs: list[str] = []
    for opt in top_opts:
        desc = _escape_zsh(opt.help_text)
        if len(opt.flags) > 1:
            excl = " ".join(opt.flags)
            braced = ",".join(opt.flags)
            top_opt_specs.append(f"'({excl})'{{{braced}}}'[{desc}]'")
        else:
            top_opt_specs.append(f"'{opt.flags[0]}[{desc}]'")

    sub_list_lines = [
        f"        '{sc.name}:{_escape_zsh(sc.help_text)}'" for sc in subcommands
    ]

    helper_funcs: list[str] = []
    dispatch_cases: list[str] = []
    for sc in subcommands:
        fn_name = f"_stlipseven_{sc.name.replace('-', '_')}"
        arg_specs: list[str] = []
        for opt in sc.options:
            desc = _escape_zsh(opt.help_text)
            if opt.takes_value:
                if opt.choices:
                    val_spec = f":{opt.flags[-1].lstrip('-')}:({' '.join(opt.choices)})"
                elif opt.is_dir:
                    val_spec = ":directory:_files -/"
                else:
                    val_spec = f":{opt.flags[-1].lstrip('-')}: "
            else:
                val_spec = ""

            if len(opt.flags) > 1:
                excl = " ".join(opt.flags)
                braced = ",".join(opt.flags)
                arg_specs.append(f"'({excl})'{{{braced}}}'[{desc}]{val_spec}'")
            else:
                arg_specs.append(f"'{opt.flags[0]}[{desc}]{val_spec}'")

        for idx, pos in enumerate(sc.positionals, start=1):
            desc = _escape_zsh(pos.help_text or pos.dest)
            if pos.choices:
                arg_specs.append(f"'{idx}:{desc}:({' '.join(pos.choices)})'")
            elif pos.is_wav:
                arg_specs.append(f"'{idx}:{desc}:_files -g \"*.wav *.WAV *.wv *.WV *.mka *.MKA\"'")
            else:
                arg_specs.append(f"'{idx}:{desc}: '")

        specs_body = " \\\n        ".join(arg_specs)
        helper_funcs.append(
            f"{fn_name}() {{\n"
            f"    _arguments -s \\\n"
            f"        {specs_body}\n"
            f"}}"
        )
        dispatch_cases.append(f"                {sc.name}) {fn_name} ;;")

    helpers_str = "\n\n".join(helper_funcs)
    top_opts_str = " \\\n        ".join(top_opt_specs)
    sub_list_str = "\n".join(sub_list_lines)
    dispatch_str = "\n".join(dispatch_cases)

    return f"""#compdef stlipseven

{helpers_str}

_stlipseven() {{
    local context state state_descr line
    typeset -A opt_args

    _arguments -C \\
        {top_opts_str} \\
        '1:command:->cmds' \\
        '*::arg:->args'

    case "$state" in
        cmds)
            local -a commands
            commands=(
{sub_list_str}
            )
            _describe -t commands 'stlipseven command' commands
            _files -g '*.wav *.WAV'
            ;;
        args)
            case "$line[1]" in
{dispatch_str}
            esac
            ;;
    esac
}}

_stlipseven "$@"
"""


def generate_fish_completion(parser: argparse.ArgumentParser) -> str:
    """Generate a fish completion script from ``parser``."""
    top_opts, subcommands = _collect_parser_spec(parser)
    lines: list[str] = [
        "# fish completion for stlipseven",
        "complete -c stlipseven -f",
    ]

    for opt in top_opts:
        parts = ["complete -c stlipseven -n '__fish_use_subcommand'"]
        parts.extend(_fish_flag_parts(opt.flags))
        if opt.help_text:
            parts.append(f"-d '{_escape_fish(opt.help_text)}'")
        lines.append(" ".join(parts))

    for sc in subcommands:
        lines.append(
            f"complete -c stlipseven -n '__fish_use_subcommand' "
            f"-a '{sc.name}' -d '{_escape_fish(sc.help_text)}'"
        )

    for sc in subcommands:
        cond = f"__fish_seen_subcommand_from {sc.name}"
        for pos in sc.positionals:
            if pos.choices:
                choices_str = " ".join(pos.choices)
                pos_cond = (
                    f"{cond}; and not __fish_seen_subcommand_from {choices_str}"
                )
                for choice in pos.choices:
                    lines.append(
                        f"complete -c stlipseven -n '{pos_cond}' -a '{choice}'"
                    )
            elif pos.is_wav:
                lines.append(f"complete -c stlipseven -n '{cond}' -F")

        for opt in sc.options:
            if opt.flags == ("-h", "--help"):
                continue
            parts = [f"complete -c stlipseven -n '{cond}'"]
            parts.extend(_fish_flag_parts(opt.flags))
            if opt.takes_value:
                if opt.choices:
                    parts.append(f"-x -a '{' '.join(opt.choices)}'")
                elif opt.is_dir:
                    parts.append("-x -a '(__fish_complete_directories)'")
                elif opt.is_file:
                    parts.append("-r")
                else:
                    parts.append("-x")
            if opt.help_text:
                parts.append(f"-d '{_escape_fish(opt.help_text)}'")
            lines.append(" ".join(parts))

    return "\n".join(lines) + "\n"


def _fish_flag_parts(flags: tuple[str, ...]) -> list[str]:
    parts: list[str] = []
    for flag in flags:
        if flag.startswith("--"):
            parts.append(f"-l {flag[2:]}")
        elif flag.startswith("-") and len(flag) == 2:
            parts.append(f"-s {flag[1]}")
    return parts


def generate_completion(shell: str, parser: argparse.ArgumentParser) -> str:
    """Generate a shell completion script for ``bash``, ``zsh``, or ``fish``."""
    if shell == "bash":
        return generate_bash_completion(parser)
    if shell == "zsh":
        return generate_zsh_completion(parser)
    if shell == "fish":
        return generate_fish_completion(parser)
    raise ValueError(f"Unsupported shell: {shell!r}. Choose from 'bash', 'zsh', 'fish'.")

"""Arguments shared by result-producing commands."""


def command(group, name, help_text, handler):
    parser = group.add_parser(name, help=help_text, description=help_text)
    parser.add_argument("--json", action="store_true", help="print a machine-readable result")
    parser.set_defaults(handler=handler)
    return parser

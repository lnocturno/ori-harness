"""Display a command result without its machine-readable envelope."""


def print_result(result):
    print(result["status"])
    for key, value in result.items():
        if key == "status" or value is None or value == []:
            continue
        label = key.replace("_", " ").capitalize()
        if key in {"subjects", "errors", "issues"}:
            print(f"{label}:")
            for line in value:
                print(f"  {line}")
            continue
        if isinstance(value, (list, tuple)):
            value = ", ".join(value)
        print(f"{label}: {value}")

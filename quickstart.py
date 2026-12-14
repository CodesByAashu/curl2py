from pathlib import Path

import curl2py


def main():
    output_path = Path("converted.py")
    print("cURL to Python | Quick mode")
    print("Paste a cURL command. Multi-line commands are supported.")
    print("The converter parses the command; it does not send the request.")
    print("Type Ctrl-D to exit.\n")

    while True:
        try:
            command = curl2py.read_command("cURL> ", "... ", "auto")
        except EOFError:
            print("\nExiting.")
            return 0
        except KeyboardInterrupt:
            print("\nExiting.")
            return 130

        try:
            result = curl2py.convert(command)
        except curl2py.Curl2PyError as exc:
            print(f"\nConversion error: {exc.render()}\n")
            continue

        print("\nREQUEST ANALYSIS\n")
        print(curl2py.analysis_report(result.ir))
        print("\nGENERATED PYTHON\n")
        print(result.code.rstrip())

        try:
            curl2py.save_code(str(output_path), result.code)
        except OSError as exc:
            print(f"\nCould not save {output_path}: {exc}")
        else:
            print(f"\nSaved Python code to: {output_path.resolve()}")

        print("\nPaste another cURL command, or press Ctrl-D to exit.\n")


if __name__ == "__main__":
    raise SystemExit(main())

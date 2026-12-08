import sys
from pathlib import Path

program = Path(sys.executable).name
if program == "tray":
    from tray import main
    main()
elif program == "server":
    from server import main
    main()
elif program == "stop-installation":
    from stop_installation import stop_at
    root = Path(sys.executable).resolve().parent
    try:
        for name in ("tray.py", "server.py"):
            stop_at(root, name)
    except (OSError, RuntimeError) as error:
        sys.exit(f"Local Web Mic: {error}")

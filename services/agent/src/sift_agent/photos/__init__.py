"""The owner's photo library (iCloud Photos), collected on their Mac (`make collect-photos`).

- `server.py`: the server side of the bundle's photo records (as sift-sync).
- `helper.py`, `apple.py`, `transcribe.py`, `collect.py`: the Mac side. They read the library
  only on the owner's Mac, when the owner runs the command.
"""

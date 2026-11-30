"""Pasto Legal entry point — assembles the app from the Semente framework.

Run with:  python main.py   (WhatsApp webhook on port 3000)
"""

from harness_guard import install_harness_error_guard
from semente.build import build_app

app = build_app("semente.yaml")

# The guard patches Harness.run at the class level; installing it after the
# app is built avoids importing the harness before the manifest/prompts setup
# and still covers every request.
install_harness_error_guard()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=3000, reload=True)

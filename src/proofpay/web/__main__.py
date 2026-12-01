"""Start the console: uv run python -m proofpay.web   (then open http://127.0.0.1:8000)"""
import uvicorn

if __name__ == "__main__":
    uvicorn.run("proofpay.web.app:app", host="127.0.0.1", port=8000, log_level="warning")

import uvicorn

if __name__ == "__main__":
    print("\n  AtoA · 本地智能体群聊\n  http://127.0.0.1:8765\n  Ctrl+C 停止服务\n", flush=True)
    uvicorn.run("backend.main:app", host="127.0.0.1", port=8765)

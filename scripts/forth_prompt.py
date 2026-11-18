"""One explicit Forth prompt using LocalScout's queue and placement checks."""
import ctypes
from ctypes import wintypes
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get('FORTH_AGENT_LOCALSCOUT_ROOT') or (Path(__file__).resolve().parent.parent.parent / 'LocalScout'))
sys.path.insert(0, str(ROOT))
from scout_runtime import config, model_router, ollama_client

MODEL = 'qwen3-coder:30b-a3b-q4_K_M'

def reply(prompt):
    if not prompt.strip():
        raise ValueError('Enter a prompt first.')
    settings = config.load_settings()
    client = ollama_client.client_from_settings(settings, tool='forth_prompt', task_class='generate', sync=True, model=MODEL)
    client.preflight = lambda: model_router.placement_problem(settings, MODEL, client.num_ctx)
    return client.chat(prompt, system='You are a helpful assistant for MASM Forth64, which uses 64-bit cells and addresses. Clearly distinguish explanations and suggestions from code that has actually been run.').text

def main():
    # The Forth benchmark owns this mutex for its entire run; avoid competing
    # with it for GPU and RAM. Hold it until the model call is finished.
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    k.CreateMutexW.restype = wintypes.HANDLE
    k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = k.CreateMutexW(None, False, 'Global\\ForthAgentBenchmarkGPU')
    if not handle: raise ctypes.WinError(ctypes.get_last_error())
    acquired = False
    try:
        rc = k.WaitForSingleObject(handle, 0)
        if rc not in (0, 0x80):
            if rc == 0x102: raise RuntimeError('The Forth qualification is using the GPU. Try again after it finishes.')
            raise ctypes.WinError(ctypes.get_last_error())
        acquired = True
        text = sys.stdin.buffer.read().decode('utf-8')
        answer = reply(text)
        sys.stdout.buffer.write(answer.encode('utf-8'))
        return 0
    finally:
        if acquired: k.ReleaseMutex(handle)
        k.CloseHandle(handle)

if __name__ == '__main__':
    try: raise SystemExit(main())
    except Exception as exc:
        sys.stderr.write(str(exc) + '\n')
        raise SystemExit(1)

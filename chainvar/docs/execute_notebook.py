"""Execute a notebook in place with jupyter_client (nbclient is not installed)."""
import json
import sys
from pathlib import Path

from jupyter_client.manager import start_new_kernel

path = Path(sys.argv[1])
nb = json.loads(path.read_text())
km, kc = start_new_kernel(kernel_name="python3", cwd=str(path.parent))
errors = []
n = 0
try:
    for idx, cell in enumerate(nb["cells"]):
        if cell["cell_type"] != "code":
            continue
        n += 1
        msg_id = kc.execute(cell["source"])
        outputs = []
        while True:
            msg = kc.get_iopub_msg(timeout=900)
            if msg["parent_header"].get("msg_id") != msg_id:
                continue
            t, c = msg["msg_type"], msg["content"]
            if t == "status" and c["execution_state"] == "idle":
                break
            if t == "stream":
                if outputs and outputs[-1]["output_type"] == "stream" and outputs[-1]["name"] == c["name"]:
                    outputs[-1]["text"] += c["text"]
                else:
                    outputs.append({"output_type": "stream", "name": c["name"], "text": c["text"]})
            elif t == "execute_result":
                outputs.append({"output_type": "execute_result", "execution_count": n,
                                "data": c["data"], "metadata": c["metadata"]})
            elif t == "display_data":
                outputs.append({"output_type": "display_data", "data": c["data"],
                                "metadata": c["metadata"]})
            elif t == "error":
                outputs.append({"output_type": "error", "ename": c["ename"], "evalue": c["evalue"],
                                "traceback": c["traceback"]})
                errors.append((idx, c["ename"], c["evalue"]))
        kc.get_shell_msg(timeout=900)
        cell["outputs"] = outputs
        cell["execution_count"] = n
        print(f"cell {idx:3d} ok" if not any(o["output_type"] == "error" for o in outputs)
              else f"cell {idx:3d} ERROR", flush=True)
finally:
    kc.stop_channels()
    km.shutdown_kernel(now=True)

path.write_text(json.dumps(nb, indent=1, ensure_ascii=False))
print(f"{n} code cells executed, {len(errors)} errors")
for e in errors:
    print("  ", e)
sys.exit(1 if errors else 0)

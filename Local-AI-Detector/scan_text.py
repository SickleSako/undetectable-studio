from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from time import perf_counter
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText


MODEL_DIR = Path(__file__).with_name("model")
VERDICTS = {"human": "Likely human", "ai": "Likely AI-written", "ai_edited": "Likely AI-edited"}


class ScanWindow:
    def __init__(self, root):
        self.root = root
        self.detector = None
        self.results = Queue()
        root.title("Local AI Text Detector")
        root.geometry("860x660")
        root.minsize(610, 460)

        frame = ttk.Frame(root, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Local AI Text Detector", font=("Segoe UI", 18, "bold")).pack(anchor="w")
        ttk.Label(frame, text="Mesmer 4B · Paste English prose or open a text file").pack(anchor="w", pady=(2, 10))

        self.editor = ScrolledText(frame, wrap="word", undo=True, font=("Segoe UI", 11), padx=8, pady=8)
        self.editor.pack(fill="both", expand=True)
        self.editor.tag_configure("ai", background="#fdddb4", foreground="#281703")
        self.editor.tag_configure("ai_edited", background="#f8edad", foreground="#241d03")
        self.editor.bind("<<Modified>>", self.on_edit)

        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(10, 8))
        self.open_button = ttk.Button(actions, text="Open text file", command=self.open_text)
        self.open_button.pack(side="left")
        self.scan_button = ttk.Button(actions, text="Scan text", command=self.start_scan)
        self.scan_button.pack(side="right")

        self.summary = tk.StringVar()
        self.status = tk.StringVar(value="Ready. Text is scanned on this PC.")
        ttk.Label(frame, textvariable=self.summary, font=("Segoe UI", 11, "bold")).pack(anchor="w")
        ttk.Label(frame, textvariable=self.status, wraplength=560).pack(anchor="w", pady=(3, 0))
        self.editor.focus_set()

    def on_edit(self, _event):
        if not self.editor.edit_modified():
            return
        self.editor.edit_modified(False)
        for label in ("ai", "ai_edited"):
            self.editor.tag_remove(label, "1.0", "end")
        self.summary.set("")
        self.status.set("Ready to scan.")

    def open_text(self):
        path = filedialog.askopenfilename(filetypes=[("Text files", "*.txt"), ("All files", "*.*")])
        if not path:
            return
        try:
            text = Path(path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            messagebox.showerror("Could not open text file", str(exc), parent=self.root)
            return
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", text)

    def start_scan(self):
        text = self.editor.get("1.0", "end-1c")
        if not text.strip():
            self.status.set("Paste some text first.")
            return
        self.scan_button.state(["disabled"])
        self.open_button.state(["disabled"])
        self.editor.configure(state="disabled")
        for label in ("ai", "ai_edited"):
            self.editor.tag_remove(label, "1.0", "end")
        self.summary.set("")
        self.status.set("Loading the model and scanning…" if self.detector is None else "Scanning…")
        Thread(target=self.scan, args=(text,), daemon=True).start()
        self.root.after(80, self.check_result)

    def scan(self, text):
        try:
            if self.detector is None:
                import torch
                from mesmer_detector import Detector

                torch.set_num_threads(8)
                self.detector = Detector(MODEL_DIR, int8=True, kernels="torch", tokens_per_batch=2048)
            started = perf_counter()
            result = self.detector.analyze(text)
            self.results.put((result, perf_counter() - started, self.detector.device, None))
        except Exception as error:
            self.results.put((None, 0, "", str(error)))

    def check_result(self):
        try:
            result, seconds, device, error = self.results.get_nowait()
        except Empty:
            self.root.after(80, self.check_result)
            return
        self.editor.configure(state="normal")
        self.scan_button.state(["!disabled"])
        self.open_button.state(["!disabled"])
        if error is not None:
            self.status.set("The scan could not finish.")
            messagebox.showerror("Scan failed", error, parent=self.root)
            return

        for sentence in result["sentences"]:
            if sentence["label"] != "human":
                self.editor.tag_add(
                    sentence["label"], f"1.0+{sentence['start']} chars", f"1.0+{sentence['end']} chars"
                )

        scores = result["probs"]
        self.summary.set(
            f"{VERDICTS[result['verdict']]}   ·   Human {scores['human']:.0%}   "
            f"AI-written {scores['ai']:.0%}   AI-edited {scores['ai_edited']:.0%}"
        )
        processor = "GPU" if device.startswith("cuda") else "CPU"
        note = "  Short text gives the model less evidence." if result["words"] < 100 else ""
        self.status.set(
            f"{result['words']:,} words · {seconds:.2f} s on {processor} · "
            f"Orange = AI-written, yellow = AI-edited.{note}"
        )


if __name__ == "__main__":
    root = tk.Tk()
    app = ScanWindow(root)
    root.mainloop()

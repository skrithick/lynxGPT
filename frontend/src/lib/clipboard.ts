/** Puts `text` on the clipboard; false when the browser would not. */
export async function copy(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Plain http has no clipboard API. The box goes beside the button: a dialog keeps the focus.
    const box = document.createElement("textarea");
    box.className = "sr";
    box.value = text;
    (document.activeElement?.parentElement ?? document.body).append(box);
    box.select();
    const done = document.execCommand("copy");
    box.remove();
    return done;
  }
}

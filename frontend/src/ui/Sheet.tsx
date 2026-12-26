import { type ReactNode, type RefObject, useRef } from "react";
import { Dialog } from "radix-ui";
import { Icon } from "./Icon.tsx";

interface Props {
  open: boolean;
  onClose: () => void;
  /** Read out as the sheet's name, and shown in its bar unless `quiet`. */
  title: string;
  quiet?: boolean;
  side?: "side" | "bottom";
  /** What gets the focus when it opens; the sheet itself without one. */
  focus?: RefObject<HTMLElement | null>;
  /** Takes the focus on closing; without it, or when it gives false, what had it before does. */
  onClosed?: () => boolean;
  children: ReactNode;
}

/** A panel over the page: from the right, or from the bottom on phones. */
export function Sheet({ open, onClose, title, quiet, side = "side", focus, onClosed, children }: Props) {
  const before = useRef<Element>(null);
  return (
    <Dialog.Root open={open} onOpenChange={(next) => !next && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="veil" />
        <Dialog.Content
          className={`sheet ${side}`}
          aria-describedby={undefined}
          onOpenAutoFocus={(e) => {
            before.current = document.activeElement;
            if (!focus?.current) return;
            e.preventDefault();
            focus.current.focus();
          }}
          onCloseAutoFocus={(e) => {
            e.preventDefault();
            if (onClosed?.()) return;
            // What opened it may have gone, as a button of the drawer has: then the menu button.
            const was = before.current;
            const back = was?.isConnected && was !== document.body ? was : document.getElementById("menu-button");
            if (back instanceof HTMLElement) back.focus();
          }}
        >
          <div className="sheet-bar">
            <Dialog.Title className={quiet ? "sr" : undefined}>{title}</Dialog.Title>
            <Dialog.Close className="ghost">
              <Icon name="close" />
              Close
            </Dialog.Close>
          </div>
          {children}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

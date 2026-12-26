import { useState } from "react";
import { Popover } from "radix-ui";
import { markAllRead, markRead, refresh, useNotifications } from "../lib/notifications.ts";
import { Link, usePath, useQuery } from "../lib/router.ts";
import { ago } from "../lib/text.ts";
import type { Notification } from "../lib/types.ts";
import { Icon, type IconName } from "./Icon.tsx";

const SECTIONS: Record<string, { name: string; icon: IconName }> = {
  nitt: { name: "NITT", icon: "book" },
  jobs: { name: "Jobs", icon: "briefcase" },
};
const nameOf = (source: string) => SECTIONS[source]?.name ?? source;

/** Where one is read. On the jobs page the search on screen stays. */
export function hrefOf({ source, id }: Pick<Notification, "source" | "id">, path = "", query = ""): string {
  if (source === "nitt") return `/nitt/?${new URLSearchParams({ notice: id })}`;
  const p = new URLSearchParams(path === "/jobs/" ? query : "");
  p.set("job", id);
  return `/jobs/?${p}`;
}

/** The focus starts on the panel, so that a second Enter does not mark all as read. */
function onPanel(e: Event) {
  e.preventDefault();
  (e.currentTarget as HTMLElement).focus();
}

/** The bell with the number of unread notifications, and the panel under it. */
export function Bell({ token }: { token: string }) {
  const { items, missing, loaded, failed } = useNotifications(token);
  const [open, setOpen] = useState(false);
  const path = usePath();
  const query = useQuery();
  const unread = items.filter((n) => !n.read).length;
  const note = failed ? "Could not check for new notifications. Trying again soon."
    : missing.length > 0 ? `${missing.map(nameOf).join(" and ")} could not be checked just now.` : "";

  return (
    <Popover.Root
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) void refresh(token);
      }}
    >
      <Popover.Trigger className="tool" title="Notifications">
        <Icon name="bell" />
        <span className="word">Notifications{unread > 0 && `, ${unread} unread`}</span>
        {unread > 0 && <span className="unread-count" aria-hidden="true">{unread > 9 ? "9+" : unread}</span>}
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content className="menu notifications" aria-labelledby="notifications-title" align="end" sideOffset={6} collisionPadding={8} onOpenAutoFocus={onPanel}>
          <div className="notifications-head">
            <h2 id="notifications-title">Notifications</h2>
            <button type="button" className="link" disabled={!unread} onClick={() => void markAllRead()}>Mark all as read</button>
          </div>
          <p className={note ? "stats notifications-note" : "sr"} role="status">{note}</p>
          {items.length > 0 ? (
            <ul>
              {items.map((n) => (
                <li key={`${n.source} ${n.id}`}>
                  <Link
                    className={n.read ? "notification" : "notification unread"}
                    href={hrefOf(n, path, query)}
                    onClick={() => {
                      void markRead(n);
                      setOpen(false);
                    }}
                  >
                    <Icon name={SECTIONS[n.source]?.icon ?? "bell"} />
                    <span className="text">
                      <span className="name">{n.title}</span>
                      {n.detail && <span className="stats">{n.detail}</span>}
                      <span className="stats">
                        <span>{nameOf(n.source)}</span>
                        <span>{ago(n.at)}</span>
                      </span>
                    </span>
                    {!n.read && <span className="dot"><span className="sr">Unread</span></span>}
                  </Link>
                </li>
              ))}
            </ul>
          ) : (
            <p className="empty">
              {loaded ? "Nothing new yet. New NITT notices show here, and new jobs that match your trackers."
                : failed ? "" : "Loading…"}
            </p>
          )}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}

import { type ReactNode, useEffect, useState } from "react";
import { Dialog, DropdownMenu } from "radix-ui";
import { useMedia, WIDE } from "../lib/hooks.ts";
import { SIGN_IN } from "../account/gate.ts";
import { Link, navigate, usePath } from "../lib/router.ts";
import { loadEmail, signOut, useEmail, useToken } from "../lib/session.ts";
import { setTheme, type Theme, useTheme } from "../lib/theme.ts";
import { Bell } from "./Bell.tsx";
import { Icon, type IconName } from "./Icon.tsx";

const THEMES: [Theme, string][] = [["system", "System"], ["light", "Light"], ["dark", "Dark"]];
const COLLAPSED = "lynx-sidebar"; // set when the sidebar was last left narrow

export function ThemeMenu() {
  const theme = useTheme();
  return (
    <DropdownMenu.Root modal={false}>
      <DropdownMenu.Trigger className="tool" title="Theme">
        <Icon name="theme" />
        <span className="word">Theme</span>
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content className="menu" side="bottom" sideOffset={6} align="end" collisionPadding={8}>
          <DropdownMenu.RadioGroup value={theme} onValueChange={(v) => setTheme(v as Theme)}>
            {THEMES.map(([value, text]) => (
              <DropdownMenu.RadioItem key={value} value={value} className="menu-item">
                {text}
                <DropdownMenu.ItemIndicator className="menu-check">
                  <Icon name="check" />
                </DropdownMenu.ItemIndicator>
              </DropdownMenu.RadioItem>
            ))}
          </DropdownMenu.RadioGroup>
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  );
}

/** Who is signed in, and the way out. */
function AccountMenu() {
  const email = useEmail();
  useEffect(() => void loadEmail(), []);

  function leave() {
    signOut();
    navigate(SIGN_IN); // without the way back: the next person may be another
  }

  return (
    <DropdownMenu.Root modal={false} onOpenChange={(open) => open && void loadEmail()}>
      <DropdownMenu.Trigger className="tool" title="Account">
        <Icon name="account" />
        <span className="word">Account</span>
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content className="menu account-menu" side="bottom" sideOffset={6} align="end" collisionPadding={8}>
          <DropdownMenu.Label className="menu-who">
            Signed in as
            <strong>{email || "…"}</strong>
          </DropdownMenu.Label>
          <DropdownMenu.Separator className="menu-line" />
          <DropdownMenu.Item className="menu-item" onSelect={leave}>
            Sign out
            <Icon name="leave" />
          </DropdownMenu.Item>
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  );
}

const SECTIONS: [href: string, name: string, icon: IconName][] = [
  ["/jobs/", "Jobs", "briefcase"],
  ["/nitt/", "NITT", "book"],
];
const ADMIN: (typeof SECTIONS)[number] = ["/jobs/admin/", "Admin", "settings"];

interface Action {
  icon: IconName;
  label: string;
  onClick: () => void;
}

interface Props {
  /** The page's main way to start over, first in the sidebar. */
  action?: Action;
  /** The page's own buttons, under the sections. */
  tools?: ReactNode;
  /** A list of the page's own, which the narrow sidebar leaves out. */
  group?: ReactNode;
  /** Buttons at the foot. */
  foot?: ReactNode;
  /** Buttons at the top right, before the notifications, the theme and the account. */
  bar?: ReactNode;
  children: ReactNode;
}

/** The wordmark as letters that can move on their own: see `.letter` in base.css. */
const STANDING = (
  <Link className="brand standing" href="/jobs/" aria-label="Lynx">
    {[..."Lynx"].map((letter) => <span key={letter} className="letter" aria-hidden="true"><span>{letter}</span></span>)}
    <i className="place" />
  </Link>
);

/** The sidebar and the panel beside it; on small screens a bar, and the sidebar as a drawer. */
export function Shell({ action, tools, group, foot, bar, children }: Props) {
  const wide = useMedia(WIDE);
  const path = usePath();
  const [drawer, setDrawer] = useState(false);
  const [narrow, setNarrow] = useState(readCollapsed);
  const collapsed = wide && narrow;
  const token = useToken();
  /** At the top right on every page: in the panel's corner, and in the bar of small screens. */
  const own = (
    <div className="own">
      {bar}
      {token && <Bell token={token} />}
      <ThemeMenu />
      {token && <AccountMenu />}
    </div>
  );

  function collapse() {
    try {
      if (narrow) localStorage.removeItem(COLLAPSED);
      else localStorage.setItem(COLLAPSED, "1");
    } catch {
      // storage is blocked: the choice lasts until the page is left
    }
    setNarrow(!narrow);
  }

  const brand = <Link className="brand" href="/jobs/">Lynx</Link>;
  const inside = (
    <>
      {action && (
        <button type="button" className="primary action" title={action.label} data-closes onClick={action.onClick}>
          <Icon name={action.icon} />
          <span className="word">{action.label}</span>
        </button>
      )}
      <nav aria-label="Sections">
        {(path === ADMIN[0] ? [...SECTIONS, ADMIN] : SECTIONS).map(([href, name, icon]) => (
          <Link key={href} href={href} title={name} data-closes aria-current={path === href ? "page" : undefined}>
            <Icon name={icon} />
            <span className="word">{name}</span>
          </Link>
        ))}
      </nav>
      {tools && <div className="tools">{tools}</div>}
      <div className="group">{!collapsed && group}</div>
      {foot && <div className="tools">{foot}</div>}
    </>
  );

  return (
    <div className={collapsed ? "shell collapsed" : "shell"}>
      {wide ? (
        <header className="sidebar">
          <div className="sidebar-head">
            <button
              type="button"
              className="ghost icon-only"
              aria-label={narrow ? "Expand sidebar" : "Collapse sidebar"}
              title={narrow ? "Expand sidebar" : "Collapse sidebar"}
              onClick={collapse}
            >
              <Icon name="sidebar" />
            </button>
            {STANDING}
          </div>
          {inside}
        </header>
      ) : (
        <header className="topbar">
          <Dialog.Root open={drawer} onOpenChange={setDrawer}>
            <Dialog.Trigger id="menu-button" className="ghost icon-only" aria-label="Menu">
              <Icon name="menu" />
            </Dialog.Trigger>
            {brand}
            <Dialog.Portal>
              <Dialog.Overlay className="veil" />
              <Dialog.Content
                className="drawer sidebar"
                aria-describedby={undefined}
                // Anything that does something closes the drawer behind it.
                onClick={(e) => (e.target as Element).closest("[data-closes]") && setDrawer(false)}
              >
                <div className="sidebar-head">
                  <Dialog.Title className="sr">Menu</Dialog.Title>
                  {brand}
                  <Dialog.Close className="ghost icon-only" aria-label="Close menu">
                    <Icon name="close" />
                  </Dialog.Close>
                </div>
                {inside}
              </Dialog.Content>
            </Dialog.Portal>
          </Dialog.Root>
          {own}
        </header>
      )}
      <div className="stage">
        <div className="panel">{children}</div>
        {wide && (
          <div className="corner">
            <svg className="curve" aria-hidden="true"><path d="M0 10.5C14 10.5 17 18 21 29S28 47.5 44 47.5" /></svg>
            {own}
          </div>
        )}
      </div>
    </div>
  );
}

function readCollapsed(): boolean {
  try {
    return localStorage.getItem(COLLAPSED) !== null;
  } catch {
    return false;
  }
}

export function Tool({ icon, onClick, children }: { icon: IconName; onClick: () => void; children: string }) {
  return (
    <button type="button" className="tool" title={children} data-closes onClick={onClick}>
      <Icon name={icon} />
      <span className="word">{children}</span>
    </button>
  );
}

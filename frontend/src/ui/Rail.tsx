import type { ReactNode } from "react";
import { DropdownMenu } from "radix-ui";
import { Link, usePath } from "../lib/router.ts";
import { setTheme, type Theme, useTheme } from "../lib/theme.ts";
import { Icon, type IconName } from "./Icon.tsx";

const THEMES: [Theme, string][] = [["system", "System"], ["light", "Light"], ["dark", "Dark"]];

function ThemeMenu() {
  const theme = useTheme();
  return (
    <DropdownMenu.Root modal={false}>
      <DropdownMenu.Trigger className="tool theme">
        <Icon name="theme" />
        Theme
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content className="menu" sideOffset={6} align="end" collisionPadding={8}>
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

const SECTIONS: [href: string, name: string, icon: IconName][] = [
  ["/jobs/", "Jobs", "briefcase"],
  ["/nitt/", "NITT", "book"],
];
const ADMIN: (typeof SECTIONS)[number] = ["/jobs/admin/", "Admin", "settings"];

/** The sections, a bar on top of small screens and on the left of wide ones. `children`: its tools. */
export function Rail({ children }: { children?: ReactNode }) {
  const path = usePath();
  return (
    <header className="rail">
      <Link className="brand" href="/jobs/">Lynx</Link>
      <nav aria-label="Sections">
        {(path === ADMIN[0] ? [...SECTIONS, ADMIN] : SECTIONS).map(([href, name, icon]) => (
          <Link key={href} href={href} aria-current={path === href ? "page" : undefined}>
            <Icon name={icon} />
            {name}
          </Link>
        ))}
      </nav>
      <div className="tools">
        {children}
        <ThemeMenu />
      </div>
    </header>
  );
}

/** `end`: at the foot of the rail, above the theme. */
export function Tool({ icon, end, onClick, children }: {
  icon: IconName; end?: boolean; onClick: () => void; children: ReactNode;
}) {
  return (
    <button type="button" className={end ? "tool end" : "tool"} onClick={onClick}>
      <Icon name={icon} />
      {children}
    </button>
  );
}

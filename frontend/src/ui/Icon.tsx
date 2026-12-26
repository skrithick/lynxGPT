export type IconName =
  | "account" | "bell" | "book" | "briefcase" | "check" | "chevron" | "close" | "external"
  | "copy" | "filter" | "home" | "leave" | "left" | "link" | "menu" | "page" | "plus" | "right" | "search" | "send"
  | "settings" | "sidebar" | "stop" | "theme" | "trash" | "wallet";

export function Icon({ name }: { name: IconName }) {
  return (
    <svg className="icon" aria-hidden="true">
      <use href={`/icons.svg#${name}`} />
    </svg>
  );
}

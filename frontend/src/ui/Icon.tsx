export type IconName =
  | "arrow" | "bell" | "book" | "briefcase" | "check" | "chevron" | "close" | "external"
  | "filter" | "leave" | "left" | "link" | "right" | "search" | "send" | "settings" | "theme";

export function Icon({ name }: { name: IconName }) {
  return (
    <svg className="icon" aria-hidden="true">
      <use href={`/icons.svg#${name}`} />
    </svg>
  );
}

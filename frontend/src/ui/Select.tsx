import { Select as Radix } from "radix-ui";
import { Icon } from "./Icon.tsx";

const NONE = "\0"; // Radix keeps "" for itself

interface Props {
  /** Read out as the menu's name; leave out when a <label> points to `id`. */
  name?: string;
  id?: string;
  value: string;
  onChange: (value: string) => void;
  /** The text of the choice that sets nothing. */
  unset: string;
  options: readonly (readonly [value: string, text: string])[];
  className?: string;
}

export function Select({ name, id, value, onChange, unset, options, className }: Props) {
  // A value from a shared link that is not one of the options still has to show.
  const strange = value && !options.some(([v]) => v === value);
  const all = strange ? [...options, [value, value] as const] : options;
  return (
    <Radix.Root value={value || NONE} onValueChange={(v) => onChange(v === NONE ? "" : v)}>
      <Radix.Trigger id={id} aria-label={name} className={`select ${className ?? ""}`} data-set={value ? "" : undefined}>
        <span className="select-text">
          <Radix.Value />
        </span>
        <Icon name="chevron" />
      </Radix.Trigger>
      <Radix.Portal>
        <Radix.Content className="menu select-menu" position="popper" sideOffset={4} collisionPadding={8}>
          <Radix.Viewport>
            {[[NONE, unset] as const, ...all].map(([v, text]) => (
              <Radix.Item key={v} value={v} className="menu-item">
                <Radix.ItemText>{text}</Radix.ItemText>
                <Radix.ItemIndicator className="menu-check">
                  <Icon name="check" />
                </Radix.ItemIndicator>
              </Radix.Item>
            ))}
          </Radix.Viewport>
        </Radix.Content>
      </Radix.Portal>
    </Radix.Root>
  );
}

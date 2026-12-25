import type { ReactNode } from "react";
import { Checkbox, Switch } from "radix-ui";
import { Icon } from "./Icon.tsx";

interface Props {
  checked: boolean | "indeterminate";
  onChange: (on: boolean) => void;
  children?: ReactNode;
  name?: string;
  disabled?: boolean;
}

/** A box with its label; without `children`, `name` is read out instead. */
export function Check({ checked, onChange, children, name, disabled }: Props) {
  const box = (
    <Checkbox.Root
      className="box"
      checked={checked}
      onCheckedChange={(on) => onChange(on === true)}
      aria-label={name}
      disabled={disabled}
    >
      <Checkbox.Indicator className="box-mark">
        {checked === "indeterminate" ? <span className="box-dash" /> : <Icon name="check" />}
      </Checkbox.Indicator>
    </Checkbox.Root>
  );
  return <label className={children ? "check" : "check bare"}>{box}{children}</label>;
}

export function Toggle({ checked, onChange, children, name, disabled }: Props & { checked: boolean }) {
  return (
    <label className="check">
      <Switch.Root className="switch" checked={checked} onCheckedChange={onChange} aria-label={name} disabled={disabled}>
        <Switch.Thumb className="switch-thumb" />
      </Switch.Root>
      {children}
    </label>
  );
}

import { useState } from "react";
import { Popover, Slider } from "radix-ui";
import { count } from "../lib/text.ts";
import { Icon } from "../ui/Icon.tsx";
import { PAY_STEPS, payStep, payText } from "./search.ts";

interface Props {
  /** Rupees a year, or "" for any pay. */
  value: string;
  onChange: (value: string) => void;
}

/** The least pay a job may have. It tells `onChange` when the thumb is let go, not on the way. */
export function PaySlider({ value, onChange }: Props) {
  const [held, setHeld] = useState<number | null>(null); // the step under a thumb being dragged
  const step = held ?? payStep(value);
  const shown = held === null ? value : PAY_STEPS[held]!;
  return (
    <div className="pay-slider">
      <p className="pay-now">
        <strong>{payText(shown)}</strong>
        {shown && <span className="stats">about ₹{count(Math.round(Number(shown) / 12_000) * 1000)} a month</span>}
      </p>
      <Slider.Root
        className="slider"
        max={PAY_STEPS.length - 1}
        value={[step]}
        onValueChange={([next]) => setHeld(next!)}
        onValueCommit={([next]) => {
          setHeld(null);
          onChange(PAY_STEPS[next!]!);
        }}
        onLostPointerCapture={() => setHeld(null)} // let go where it was: nothing is committed
      >
        <Slider.Track className="slider-track">
          <Slider.Range className="slider-range" />
        </Slider.Track>
        <Slider.Thumb className="slider-thumb" aria-label="Minimum pay" aria-valuetext={payText(shown)} />
      </Slider.Root>
      <p className="pay-ends stats" aria-hidden="true">
        <span>Any</span>
        <span>₹1 Cr</span>
      </p>
    </div>
  );
}

/** The slider behind a button in the row of filters. */
export function PayFilter({ value, onChange }: Props) {
  return (
    <Popover.Root>
      <Popover.Trigger className="filter select" data-set={value ? "" : undefined}>
        <span className="select-text">{value ? payText(value) : "Minimum pay"}</span>
        <Icon name="chevron" />
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content className="menu pay-menu" aria-label="Minimum pay" align="start" sideOffset={6} collisionPadding={16}>
          <PaySlider value={value} onChange={onChange} />
          <p className="stats">Jobs that don't state their pay in rupees are left out once you set this.</p>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}

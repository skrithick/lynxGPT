import { useState } from "react";
import { Popover, Slider } from "radix-ui";
import { Icon } from "../ui/Icon.tsx";
import { nearest, type Steps } from "./search.ts";

interface Props {
  of: Steps;
  /** "" for any. */
  value: string;
  onChange: (value: string) => void;
}

/** One value out of the steps. The thumb goes where the finger goes, and settles on the nearest step
 * when it is let go; only then is `onChange` told. */
export function StepSlider({ of, value, onChange }: Props) {
  const [held, setHeld] = useState<number | null>(null); // where a thumb being dragged is, also between steps
  const [dragging, setDragging] = useState(false);
  const shown = held === null ? value : of.steps[Math.round(held)]!;
  return (
    <div>
      <p className="step-now">
        <strong>{of.text(shown)}</strong>
        {of.aside && <span className="stats">{shown && of.aside(shown)}</span>}
      </p>
      <Slider.Root
        className="slider"
        data-dragging={dragging ? "" : undefined}
        max={of.steps.length - 1}
        step={dragging ? 0.01 : 1} // the arrow keys go by whole steps
        value={[held ?? nearest(of.steps, value)]}
        onValueChange={([next]) => setHeld(next!)}
        onValueCommit={([next]) => {
          setHeld(null);
          onChange(of.steps[Math.round(next!)]!);
        }}
        onPointerDown={() => setDragging(true)}
        onLostPointerCapture={() => {
          setHeld(null); // let go where it was: nothing is committed
          setDragging(false);
        }}
      >
        <Slider.Track className="slider-track">
          <Slider.Range className="slider-range" />
        </Slider.Track>
        <Slider.Thumb className="slider-thumb" aria-label={of.name} aria-valuetext={of.text(shown)} />
      </Slider.Root>
      <p className="step-ends stats" aria-hidden="true">
        {of.ends.map((end) => <span key={end}>{end}</span>)}
      </p>
    </div>
  );
}

/** The slider behind a button in the row of filters. */
export function StepFilter({ of, value, onChange }: Props) {
  return (
    <Popover.Root>
      <Popover.Trigger className="filter select" data-set={value ? "" : undefined}>
        <span className="select-text">{value ? of.text(value) : of.unset}</span>
        <Icon name="chevron" />
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content className="menu step-menu" aria-label={of.name} align="start" sideOffset={6} collisionPadding={16}>
          <StepSlider of={of} value={value} onChange={onChange} />
          <p className="stats">{of.note}</p>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}

import { type RefObject, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { Popover, Toggle } from "radix-ui";
import { PHONE, useMedia } from "../lib/hooks.ts";
import { count } from "../lib/text.ts";
import type { Facets } from "../lib/types.ts";
import { Check } from "../ui/Check.tsx";
import { Icon } from "../ui/Icon.tsx";
import { Select } from "../ui/Select.tsx";
import { Sheet } from "../ui/Sheet.tsx";
import { label } from "./format.ts";
import { PayFilter } from "./PaySlider.tsx";
import {
  type Change, chips, clearFilters, FACETS, facetRows, FLAGS, isFiltered, SELECTS, set, toggle,
} from "./search.ts";

interface Props {
  p: URLSearchParams;
  facets: Facets;
  go: (change: Change) => void;
  /** "1,204 jobs" */
  total: string;
  onTrack: () => void;
}

export function Filters({ p, facets, go, total, onTrack }: Props) {
  const phone = useMedia(PHONE);
  const [open, setOpen] = useState(false);
  const more = useRef<HTMLButtonElement>(null);
  const chipList = useRef<HTMLUListElement>(null);
  const cities = p.getAll("city");
  const active = chips(p);

  const facetList = <FacetList p={p} facets={facets} go={go} />;
  const moreFilters = (
    <button
      ref={more}
      type="button"
      className="filter"
      aria-haspopup="dialog"
      aria-expanded={open}
      onClick={phone ? () => setOpen(true) : undefined} // else Popover.Trigger opens it
    >
      <Icon name="filter" />
      More filters
    </button>
  );

  return (
    <>
      <Popover.Root open={open && !phone} onOpenChange={setOpen}>
        <Popover.Anchor asChild>
          <div className="quick" role="group" aria-label="Filters">
            <Toggle.Root
              className="filter"
              pressed={p.get("fresher") === "true"}
              onPressedChange={(on) => go((next) => set(next, "fresher", on && "true"))}
            >
              Freshers
            </Toggle.Root>
            <CitySelect chosen={cities} facets={facets} go={go} />
            <PayFilter
              value={p.get("min_salary") ?? ""}
              onChange={(value) => go((next) => set(next, "min_salary", value))}
            />
            {SELECTS.map(({ key, name, unset, options }) => (
              <Select
                key={key}
                className="filter"
                name={name}
                unset={unset}
                options={options}
                value={p.get(key) ?? ""}
                onChange={(value) => go((next) => set(next, key, value))}
              />
            ))}
            {phone ? moreFilters : <Popover.Trigger asChild>{moreFilters}</Popover.Trigger>}
            {isFiltered(p) && (
              <button
                type="button"
                className="link"
                onClick={() => {
                  go(clearFilters);
                  more.current?.focus();
                }}
              >
                Clear filters
              </button>
            )}
            <button type="button" className="ghost track" aria-haspopup="dialog" onClick={onTrack}>
              <Icon name="bell" />
              Track this search
            </button>
          </div>
        </Popover.Anchor>
        <Popover.Portal>
          <Popover.Content className="menu more-filters" aria-label="Filters" align="start" sideOffset={6} collisionPadding={16}>
            {facetList}
          </Popover.Content>
        </Popover.Portal>
      </Popover.Root>
      <Sheet open={open && phone} onClose={() => setOpen(false)} title="Filters" side="bottom">
        <div className="sheet-body">{facetList}</div>
        <div className="sheet-foot">
          <button type="button" className="primary full" onClick={() => setOpen(false)}>Show {total}</button>
        </div>
      </Sheet>
      {active.length > 0 && (
        <ul ref={chipList} className="chips" aria-label="Active filters">
          {active.map((chip) => (
            <li key={chip.id}>
              <button
                type="button"
                className="chip"
                aria-label={`Remove filter ${chip.text}`}
                onClick={() => {
                  flushSync(() => go(chip.remove));
                  focusFirst(chipList, more);
                }}
              >
                <span>{chip.text}</span>
                <Icon name="close" />
              </button>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function focusFirst(list: RefObject<HTMLUListElement | null>, otherwise: RefObject<HTMLButtonElement | null>) {
  (list.current?.querySelector("button") ?? otherwise.current)?.focus();
}

/** Adds a city; the chosen ones are chips. */
function CitySelect({ chosen, facets, go }: { chosen: string[]; facets: Facets; go: Props["go"] }) {
  const options = (facets.city ?? [])
    .filter(([city]) => !chosen.includes(city))
    .map(([city, n]) => [city, `${city} (${count(n)})`] as const);
  return (
    <Select
      className={`filter ${chosen.length ? "on" : ""}`}
      name="Location"
      unset={chosen.length ? "Another location" : "Location"}
      options={options}
      value=""
      onChange={(city) => city && go((next) => toggle(next, "city", city, true))}
    />
  );
}

function FacetList({ p, facets, go }: { p: URLSearchParams; facets: Facets; go: Props["go"] }) {
  const flags = FLAGS.map(([key, answer, name]) => ({
    key, answer, name,
    on: p.get(key) === answer,
    n: facets[key]?.find(([value]) => value === answer)?.[1],
  })).filter(({ on, n }) => on || n);
  return (
    <div className="facets">
      {FACETS.map(([key, title]) => {
        const chosen = p.getAll(key);
        const rows = facetRows(facets, key, chosen);
        if (!rows.length) return null;
        return (
          <fieldset key={key}>
            <legend>{title}</legend>
            {rows.map(([value, n]) => (
              <Check
                key={value}
                checked={chosen.includes(value)}
                onChange={(on) => go((next) => toggle(next, key, value, on))}
              >
                <span>{label(value)}</span>
                {n !== null && <span className="n">{count(n)}</span>}
              </Check>
            ))}
          </fieldset>
        );
      })}
      {flags.length > 0 && (
        <fieldset>
          <legend>Also</legend>
          {flags.map(({ key, answer, name, on, n }) => (
            <Check key={key} checked={on} onChange={(now) => go((next) => set(next, key, now && answer))}>
              <span>{name}</span>
              {n && <span className="n">{count(n)}</span>}
            </Check>
          ))}
        </fieldset>
      )}
    </div>
  );
}

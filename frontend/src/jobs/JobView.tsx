import { type MouseEvent, type RefObject, useState } from "react";
import { plainClick } from "../lib/router.ts";
import { count, webUrl } from "../lib/text.ts";
import type { Job, JobDetail } from "../lib/types.ts";
import { Markdown } from "../lib/markdown.tsx";
import { Icon } from "../ui/Icon.tsx";
import { dateOnly, experience, initials, label, places, posted, salary, workMode } from "./format.ts";
import { jobHref } from "./search.ts";

export function Initials({ company }: { company: string }) {
  const { text, tint } = initials(company);
  return <span className={`initials tint${tint}`} aria-hidden="true">{text}</span>;
}

function facts(job: JobDetail): [string, string][] {
  const cities = job.cities.join(", ");
  const yesNo = (value: boolean | null, yes: string, no: string) => (value === null ? "" : value ? yes : no);
  const rows: [string, string | null | false][] = [
    ["Salary", salary(job)],
    ["Experience", experience(job) || job.experience_level || (job.fresher && "Freshers welcome")],
    ["Where", cities || job.location],
    ["Office", cities && job.location && !job.cities.includes(job.location) ? job.location : ""],
    ["Work mode", workMode(job)],
    ["Job type", job.job_type && label(job.job_type)],
    ["Shift", job.shift && label(job.shift)],
    ["Category", job.category],
    ["Industry", job.industry],
    ["Education", job.education || (job.degree && label(job.degree))],
    ["Branch", job.branches.join(", ")],
    ["Marks", [job.cgpa_min && `${job.cgpa_min} CGPA`, job.marks_min && `${job.marks_min}%`].filter(Boolean).join(", ")],
    ["Passing out", job.grad_years.join(", ")],
    ["Travel", yesNo(job.travel, "Needed", "None")],
    ["Relocation", yesNo(job.relocation, "Employer helps", "No help")],
    ["Benefits", job.benefits.join(", ")],
    ["Interview", job.walk_in && "Walk-in"],
    ["Open to", job.women && "Women only or preferred"],
    ["Apply by", job.closes_on && dateOnly(job.closes_on)],
    ["Openings", job.openings > 1 ? count(job.openings) : ""],
  ];
  return rows.filter((row): row is [string, string] => Boolean(row[1]));
}

/** The key points first and the full text behind them; without points, the text. */
function Description({ job }: { job: JobDetail }) {
  const lists = [["What you will do", job.key_duties], ["What you need", job.key_needs]] as const;
  const text = job.description ? <Markdown source={job.description} />
    : <p>{job.summary || "No description was published. See the original posting."}</p>;
  if (!lists.some(([, points]) => points.length)) return <div className="description prose">{text}</div>;
  return (
    <div className="description">
      <div className="prose">
        {job.summary && <p>{job.summary}</p>}
        {lists.filter(([, points]) => points.length).map(([title, points]) => (
          <section key={title}>
            <h3>{title}</h3>
            <ul>{points.map((point, i) => <li key={i}>{point}</li>)}</ul>
          </section>
        ))}
      </div>
      {job.description ? (
        <details className="full-text">
          <summary>Full description</summary>
          <div className="prose">{text}</div>
        </details>
      ) : (
        <p className="stats">This is a summary. The original posting has the full text.</p>
      )}
    </div>
  );
}

interface Props {
  job: JobDetail;
  p: URLSearchParams;
  title: RefObject<HTMLHeadingElement | null>;
  onSkill: (skill: string) => void;
  onOpen: (id: string) => void;
}

export function JobView({ job, p, title, onSkill, onOpen }: Props) {
  const head = [!job.is_active && "No longer listed", posted(job)].filter(Boolean).join(". ");
  const rows = facts(job);
  return (
    <>
      <header className="job-head">
        <div className="who">
          <Initials company={job.company} />
          <div>
            <p className="company">{job.company}</p>
            <p className="when">{head}</p>
          </div>
        </div>
        <h2 ref={title} tabIndex={-1}>{job.title || "Untitled role"}</h2>
        {rows.length > 0 && (
          <dl className="facts">
            {rows.map(([term, value]) => (
              <div key={term} className={term === "Salary" ? "salary" : undefined}>
                <dt>{term}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
        )}
      </header>
      {job.skills.length > 0 && (
        <ul className="skills" aria-label="Skills">
          {job.skills.map((skill) => (
            <li key={skill}>
              <button type="button" className="skill" title={`Search jobs asking for ${skill}`} onClick={() => onSkill(skill)}>
                {skill}
              </button>
            </li>
          ))}
        </ul>
      )}
      <Description job={job} />
      {job.similar.length > 0 && (
        <section className="similar">
          <h3>Similar jobs</h3>
          <ul>
            {job.similar.map((other) => (
              <li key={other.id}>
                <JobLink job={other} p={p} onOpen={onOpen} />
                <span>{[other.company, places(other), salary(other)].filter(Boolean).join(", ")}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </>
  );
}

/** A real link, so that it can be opened in a new tab; a plain click opens the job here. */
export function JobLink({ job, p, onOpen, current }: {
  job: Job; p: URLSearchParams; onOpen: (id: string) => void; current?: boolean;
}) {
  return (
    <a
      className="title"
      href={jobHref(p, job.id)}
      data-job={job.id}
      aria-current={current || undefined}
      onClick={(e: MouseEvent) => {
        if (!plainClick(e)) return;
        e.preventDefault();
        onOpen(job.id);
      }}
    >
      {job.title || "Untitled role"}
    </a>
  );
}

async function copy(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Plain http has no clipboard API. The box goes beside the button: a dialog keeps the focus.
    const box = document.createElement("textarea");
    box.className = "sr";
    box.value = text;
    (document.activeElement?.parentElement ?? document.body).append(box);
    box.select();
    const done = document.execCommand("copy");
    box.remove();
    return done;
  }
}

export function JobFoot({ job, onCompany, onSay }: {
  job: JobDetail; onCompany: (company: string) => void; onSay: (text: string) => void;
}) {
  const [copied, setCopied] = useState("Copy link");
  const url = webUrl(job.url);
  return (
    <div className="sheet-foot">
      {url && (
        <a className="primary" href={url} target="_blank" rel="noopener noreferrer" title={new URL(url).hostname}>
          Apply on company site
          <Icon name="external" />
        </a>
      )}
      <button
        type="button"
        onClick={async (e) => {
          const button = e.currentTarget;
          const link = new URL(jobHref(new URLSearchParams(), job.id), location.origin).href;
          const said = (await copy(link)) ? "Link copied" : "Could not copy";
          button.focus();
          setCopied(said);
          onSay(said);
        }}
      >
        <Icon name="link" />
        {copied}
      </button>
      {job.company && (
        <button type="button" className="ghost more" onClick={() => onCompany(job.company)}>
          More from this company
        </button>
      )}
    </div>
  );
}

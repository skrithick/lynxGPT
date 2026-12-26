// Made-up jobs, in the shape of jobs/routes.py. Companies and addresses do not exist.

import type { FailedSite, Job, JobDetail } from "../src/lib/types.ts";

const DAY = 86_400_000;
const ago = (days: number) => new Date(Date.now() - days * DAY).toISOString();
const inDays = (days: number) => new Date(Date.now() + days * DAY).toISOString().slice(0, 10);

type Role = Pick<Job, "title" | "category" | "skills"> & { duties: string[]; needs: string[]; branches: string[] };

const ROLES: Role[] = [
  {
    title: "Software Engineer, Payments Platform", category: "Software Development",
    skills: ["Java", "Spring Boot", "PostgreSQL", "Kafka", "AWS"], branches: ["Computer Science & IT"],
    duties: ["Build and run the services that settle card and UPI payments", "Review designs and code with a team of six", "Take part in the on-call rota, one week in seven"],
    needs: ["Two years with Java or another typed language", "Working knowledge of SQL and message queues", "Care for tests and clear writing"],
  },
  {
    title: "Graduate Engineer Trainee", category: "Engineering",
    skills: ["AutoCAD", "SolidWorks", "Six Sigma"], branches: ["Mechanical", "Electrical", "Civil"],
    duties: ["Rotate through production, quality and maintenance in the first year", "Keep daily records of line output and losses"],
    needs: ["B.E. or B.Tech. completed in 2026 or 2027", "At least 7 CGPA with no standing arrears"],
  },
  {
    title: "Data Analyst", category: "Data & Analytics",
    skills: ["SQL", "Python", "Power BI", "Tableau"], branches: ["Computer Science & IT", "Data Science & AI"],
    duties: ["Answer questions from operations with SQL and short written reports", "Look after the weekly dashboards"],
    needs: ["One to three years in an analyst role", "Good spoken and written English"],
  },
  {
    title: "RTL Design Engineer", category: "Hardware & Semiconductors",
    skills: ["Verilog", "SystemVerilog", "UVM", "RTL Design"], branches: ["Electronics & Communication"],
    duties: ["Write RTL for memory controllers and take it through synthesis", "Work with verification on coverage"],
    needs: ["Verilog or SystemVerilog", "An understanding of timing closure"],
  },
  {
    title: "Backend Developer Intern", category: "Software Development",
    skills: ["Python", "FastAPI", "Docker"], branches: ["Computer Science & IT"],
    duties: ["Ship small features with a mentor", "Write tests for what you change"],
    needs: ["A project you can show and explain", "Free for six months from January"],
  },
  {
    title: "Site Reliability Engineer (Night shift, Kubernetes and Observability)", category: "IT & Infrastructure",
    skills: ["Kubernetes", "Terraform", "Linux", "Docker", "CI/CD"], branches: ["Computer Science & IT"],
    duties: ["Keep three clusters healthy and cheap", "Lead incident reviews without blame"],
    needs: ["Four years of running production systems", "Terraform, Linux and one scripting language"],
  },
  {
    title: "Structural Design Engineer", category: "Engineering",
    skills: ["Revit", "AutoCAD"], branches: ["Civil"],
    duties: ["Design steel and concrete frames to IS codes", "Check drawings before they go to site"],
    needs: ["B.E. Civil; M.E. Structures is a plus", "STAAD Pro or ETABS"],
  },
  {
    title: "Machine Learning Engineer", category: "Data & Analytics",
    skills: ["Python", "PyTorch", "Machine Learning", "LLM"], branches: ["Data Science & AI"],
    duties: ["Train and serve ranking models", "Measure them against a plain baseline first"],
    needs: ["Three years with Python in production", "PyTorch, and sound statistics"],
  },
];
const COMPANIES = [
  "Kaveri Payments", "Nilgiri Motors", "Palk Semiconductors", "Adyar Analytics", "Vaigai Infrastructure",
  "Cauvery Cloud Systems", "Pamban Logistics", "Meenakshi Health", "Thamirabarani Power and Transmission",
];
const INDUSTRIES = [
  "Banking & Financial Services", "Automotive", "Semiconductors & Electronics", "IT & Software",
  "Construction & Real Estate", "IT & Software", "Logistics & Transport", "Healthcare", "Oil, Gas & Power",
];
const PLACES = [["Bengaluru"], ["Chennai"], ["Hyderabad", "Pune"], ["Tiruchirappalli"], ["Gurugram", "Noida", "Mumbai", "Pune", "Kochi"], ["Coimbatore"]];
const MODES = ["onsite", "hybrid", null, "remote", "onsite"];
const PAY = [[1_200_000, 1_800_000], [450_000, 650_000], [null, null], [1_400_000, 2_600_000], [25_000, 40_000], [null, null], [600_000, 900_000]] as const;

const text = (role: Role, company: string) => `## About the role

${company} is looking for a **${role.title}**. You will join a small team that owns its work from the first sketch to the day after release. The original posting is at [the careers page](https://careers.example.com/openings).

## What you will do

${role.duties.map((d) => `- ${d}`).join("\n")}

## What we look for

${role.needs.map((d, i) => `${i + 1}. ${d}`).join("\n")}

Questions go to the recruiter named at https://careers.example.com/contact. <script>alert("this is text, not code")</script>`;

export const JOBS: JobDetail[] = Array.from({ length: 63 }, (_, i): JobDetail => {
  const role = ROLES[i % ROLES.length]!;
  const at = (i * 4 + Math.floor(i / 8)) % COMPANIES.length;
  const company = COMPANIES[at]!;
  const intern = role.title.includes("Intern");
  const fresher = intern || role.title.includes("Trainee");
  const [min, max] = intern ? PAY[4] : fresher ? PAY[1] : PAY[i % PAY.length === 4 ? 0 : i % PAY.length]!;
  const mode = MODES[i % MODES.length]!;
  const cities = PLACES[(i * 5) % PLACES.length]!;
  const bare = i % 9 === 5; // what a posting without details looks like
  return {
    id: `mock-${i + 1}`,
    title: i >= ROLES.length ? `${["Senior", "Lead", "Associate"][i % 3]} ${role.title}`.replace(/^\w+ (?=Graduate|Backend)/, "") : role.title,
    company,
    location: cities.join("; "),
    job_type: intern ? "internship" : i % 7 === 6 ? "contract" : "full_time",
    salary_text: null,
    salary_min: min, salary_max: max, salary_currency: min ? "INR" : null, salary_period: intern ? "month" : min ? "year" : null,
    posted_at: i % 6 === 4 ? null : `${ago(i * 0.7 + 0.1).slice(0, 10)}T00:00:00Z`, posted_or_older: i > 43,
    remote: mode === "remote",
    country: "IN",
    url: `https://careers.example.com/openings/${i + 1}`,
    first_seen_at: ago(i * 0.7),
    is_active: i !== 2,
    site: company.toLowerCase().replaceAll(" ", "-"),
    cities, work_mode: mode,
    category: role.category,
    experience_min: fresher ? 0 : (i % 5) + 1, experience_max: fresher ? 1 : i % 2 ? (i % 5) + 4 : null,
    skills: bare ? [] : role.skills,
    summary: bare ? null : `Join ${company} as part of the ${role.category?.toLowerCase()} team, working on systems that thousands of people rely on every day.`,
    fresher,
    closes_on: i % 3 === 0 ? inDays((i % 12) + 2) : null,
    industry: INDUSTRIES[at]!,
    description: i % 9 === 7 ? null : text(role, company),
    education: null,
    degree: bare ? null : "bachelors",
    branches: bare ? [] : role.branches,
    benefits: i % 2 ? [] : ["Health insurance", "Learning support", "Paid leave"],
    shift: role.title.includes("Night") ? "night" : null,
    travel: i % 5 === 0 ? false : null, relocation: i % 4 === 0 ? true : null,
    cgpa_min: fresher ? 7 : null, marks_min: fresher ? 60 : null,
    grad_years: fresher ? [2026, 2027] : [],
    walk_in: null, women: i % 20 === 10 ? true : null,
    key_duties: bare ? [] : role.duties, key_needs: bare ? [] : role.needs,
    experience_level: fresher ? "Entry level" : i % 3 === 0 && i >= 8 ? "Senior" : null,
    changes: [], similar: [],
  };
});

const DETAILS = [
  "description", "education", "degree", "branches", "benefits", "shift", "travel", "relocation", "cgpa_min",
  "marks_min", "grad_years", "walk_in", "women", "key_duties", "key_needs", "experience_level", "changes", "similar",
];

/** A job as the list shows it. */
export const card = (job: JobDetail): Job =>
  Object.fromEntries(Object.entries(job).filter(([key]) => !DETAILS.includes(key))) as unknown as Job;

/** The sites that no scraper could read, by their state. */
export function failedSites(): Record<string, FailedSite[]> {
  const site = (state: string, company: string, reason: string, fails: number, note: string | null): FailedSite => {
    const slug = company.toLowerCase().replaceAll(" ", "-");
    return { slug, company, url: `https://${slug}.example.com/careers/openings`, state, reason, fail_streak: fails, last_run_at: ago(fails / 3), note };
  };
  return {
    waiting: [
      site("waiting", "Pamban Logistics", "The page needs a sign-in before it lists any job", 6, null),
      site("waiting", "Meenakshi Health", "No listing was found: the page is a single picture", 3, null),
      site("waiting", "Thamirabarani Power and Transmission", "Timed out after 60 seconds in the browser", 14, null),
      site("waiting", "Kollidam Textiles", "Access denied (403) from every address that was tried", 1, null),
    ],
    approved: [site("approved", "Vaigai Infrastructure", "The listing loads from an address that changes daily", 4, null)],
    failed: [site("failed", "Nilgiri Motors", "No listing was found", 9, "The script Claude wrote returned 0 jobs in 3 runs")],
    done: [],
  };
}

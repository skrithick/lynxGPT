// Made-up notices and answers, in the shape of nitt/routes.py.

import type { Answer, Notice } from "../src/lib/types.ts";

const DAY = 86_400_000;
// Times of this app are UTC, written without a time zone.
const ago = (days: number) => new Date(Date.now() - days * DAY).toISOString().slice(0, 19);

const TITLES = [
  "End-semester examination timetable, January 2027 session (B.Tech. and B.Arch.)",
  "Hostel mess fee for the even semester 2026-27: last date and mode of payment",
  "Institute merit scholarship 2026-27: call for applications",
  "Library timings during the vacation",
  "Registration for the even semester",
  "Walk-in interview for Junior Research Fellow, Department of Civil Engineering",
  "Holiday list for the calendar year 2027",
  "Revised academic calendar 2026-27",
  "Course on finite element methods for practising engineers",
  "Tender for the supply of laboratory chairs",
  "Ph.D. admission, January 2027: shortlisted candidates",
  "Bus schedule between the campus and the railway station",
];

export const NOTICES: Notice[] = Array.from({ length: 96 }, (_, i) => ({
  id: i + 1,
  canonical_url: `https://www.nitt.edu/example/notices/${i + 1}${i % 3 === 1 ? "" : ".pdf"}`,
  title: i < TITLES.length ? TITLES[i]! : `${TITLES[i % TITLES.length]!} (no. ${i + 1})`,
  published_at: i > 93 ? null : ago(i * 1.8 + 0.4),
  current_hash: `hash-${i}`,
  version_count: 1,
  first_seen_at: ago(i * 1.8),
  last_checked_at: ago(0.1),
}));

export const noticeText = (title: string) => `# ${title}

This is an example text for working on the page. It is not a notice of the institute.

1. Students shall complete the form on the portal before **5 p.m. on the last day**.
2. A late fee applies for three working days after that.
3. Requests that arrive later are not considered.

Details are at https://www.nitt.edu/example/office. For questions, write to the office during working hours.`;

const EXAMPLE: Answer = {
  answer: `The even-semester mess fee is **₹24,000**, paid in one go through the student portal [1]. This is example data, not a real answer.

### What to pay
- Mess advance: ₹24,000 [1]
- Room rent and electricity: ₹6,500 a semester [2]
- A late fee of ₹50 a day after the last date [1]

Students with an institute scholarship may ask the hostel office to pay in two parts [2][3].`,
  sources: [
    { type: "notice", title: TITLES[1]!, url: "https://www.nitt.edu/example/notices/2" },
    { type: "page", title: "Hostels: fees and rules", url: "https://www.nitt.edu/example/hostels/fees" },
    { type: "page", title: "Scholarships", url: "https://www.nitt.edu/example/scholarships" },
  ],
};
const NOTHING: Answer = { answer: "I don't have enough information to answer that.", sources: [] };

export const answerTo = (question: string): Answer => (/nothing/i.test(question) ? NOTHING : EXAMPLE);

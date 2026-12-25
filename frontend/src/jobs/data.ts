import { useEffect, useReducer, useState } from "react";
import { get, isTimeout, useLatest } from "../lib/hooks.ts";
import { ApiError } from "../lib/session.ts";
import type { Facets, JobDetail, JobPage, Stats } from "../lib/types.ts";
import { facetQuery } from "./search.ts";

export function explain(error: unknown): string {
  if (!navigator.onLine) return "You are offline. Results will refresh when the connection returns.";
  if (isTimeout(error)) return "The server took too long to answer.";
  if (error instanceof ApiError) return `The server could not answer (${error.status}: ${error.message}).`;
  return "Could not reach the server.";
}

const useRetry = () => useReducer((n: number) => n + 1, 0);

/** The page of results for `query`. The last one stays until the next is there. */
export function useJobSearch(query: string) {
  const [found, setFound] = useState<{ query: string; page: JobPage } | null>(null);
  const [failed, setFailed] = useState<{ query: string; why: string } | null>(null);
  const [facets, setFacets] = useState<{ key: string; counts: Facets }>({ key: "", counts: {} });
  const [tries, retry] = useRetry();
  const facetKey = facetQuery(query);
  // Facets only come with offset 0, so a link to a later page asks for them separately.
  const facetsApart = Number(new URLSearchParams(query).get("offset")) > 0 && facets.key !== facetKey;

  useEffect(() => {
    const ctl = new AbortController();
    get<JobPage>(`jobs?${query}`, ctl.signal).then(
      (page) => {
        if (ctl.signal.aborted) return;
        setFound({ query, page });
        setFailed(null);
        if (page.facets) setFacets({ key: facetQuery(query), counts: page.facets });
      },
      (error: unknown) => {
        if (!ctl.signal.aborted) setFailed({ query, why: explain(error) });
      },
    );
    return () => ctl.abort();
  }, [query, tries]);

  useEffect(() => {
    if (!facetsApart) return;
    const ctl = new AbortController();
    get<JobPage>(`jobs?${facetKey}`, ctl.signal).then(
      (page) => {
        if (!ctl.signal.aborted && page.facets) setFacets({ key: facetKey, counts: page.facets });
      },
      () => {}, // the search itself reports the failure
    );
    return () => ctl.abort();
  }, [facetsApart, facetKey, tries]);

  const offline = useLatest(() => setFailed({ query, why: explain(null) }));
  useEffect(() => {
    addEventListener("online", retry);
    addEventListener("offline", offline);
    return () => {
      removeEventListener("online", retry);
      removeEventListener("offline", offline);
    };
  }, [offline, retry]);

  return {
    page: found?.page ?? null,
    /** `page` answers this very query, not the one before. */
    settled: found?.query === query,
    problem: failed?.query === query ? failed.why : null,
    facets: facets.counts,
    retry,
  };
}

type Loaded = { id: string } & ({ job: JobDetail } | { gone: boolean; why: string });

/** One job. `shown` is the last that came, which may still be the one before `id`. */
export function useJob(id: string | null) {
  const [shown, setShown] = useState<Loaded | null>(null);
  const [tries, retry] = useRetry();
  useEffect(() => {
    if (!id) return;
    const ctl = new AbortController();
    get<JobDetail>(`jobs/${encodeURIComponent(id)}`, ctl.signal).then(
      (job) => {
        if (!ctl.signal.aborted) setShown({ id, job });
      },
      (error: unknown) => {
        if (ctl.signal.aborted) return;
        const gone = error instanceof ApiError && error.status === 404;
        setShown({ id, gone, why: explain(error) });
      },
    );
    return () => ctl.abort();
  }, [id, tries]);
  return { shown, retry };
}

export function useStats(): Stats | null {
  const [stats, setStats] = useState<Stats | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    get<Stats>("jobs/stats", ctl.signal).then(setStats, () => {}); // the line is optional
    return () => ctl.abort();
  }, []);
  return stats;
}

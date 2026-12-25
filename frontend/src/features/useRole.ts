import { useQuery } from "@tanstack/react-query";
import { api, getToken } from "../api/client";
import type { components } from "../api/schema.gen";

export type Role = "admin" | "operator" | "observer";
export type Me = components["schemas"]["MeOut"];
export type UserAccount = components["schemas"]["UserOut"];

/** Who is signed in (ADR-026, ADR-039). Undefined while loading. */
export function useMe(): Me | undefined {
  const { data } = useQuery({ queryKey: ["me", getToken()], queryFn: () => api<Me>("/auth/me"), staleTime: 60_000 });
  return data;
}

/** Defaults to admin while loading so nothing flickers for the admin. */
export function useRole(): Role {
  return useMe()?.role ?? "admin";
}

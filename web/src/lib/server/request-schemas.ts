import { z } from "zod";

const githubRepoUrlSchema = z.string().min(1).max(300).url().refine((value) => {
  const url = new URL(value);
  const pathParts = url.pathname.split("/").filter(Boolean);
  return (
    url.protocol === "https:" &&
    url.hostname === "github.com" &&
    !url.username &&
    !url.password &&
    !url.port &&
    !url.search &&
    !url.hash &&
    pathParts.length === 2
  );
});

export const ingestRequestSchema = z.object({
  repo_url: githubRepoUrlSchema,
  force: z.boolean().default(false),
});

export const chatRequestSchema = z.object({
  question: z.string().min(1).max(6_000),
  repo_name: z.string().min(1).max(200),
  history: z
    .array(
      z.object({
        role: z.string().min(1).max(20),
        content: z.string().min(1).max(12_000),
      }),
    )
    .max(8)
    .default([]),
});

export async function parseJsonRequest<T>(
  request: Request,
  schema: z.ZodType<T>,
): Promise<{ success: true; data: T } | { success: false; response: Response }> {
  let body: unknown;
  try {
    body = await request.json();
  } catch {
    return {
      success: false,
      response: Response.json({ error: "INVALID_JSON" }, { status: 400 }),
    };
  }

  const result = schema.safeParse(body);
  if (!result.success) {
    return {
      success: false,
      response: Response.json({ error: "INVALID_REQUEST" }, { status: 400 }),
    };
  }

  return { success: true, data: result.data };
}

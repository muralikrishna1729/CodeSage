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

const MAX_REQUEST_BODY_BYTES = 128 * 1024;

export async function parseJsonRequest<T>(
  request: Request,
  schema: z.ZodType<T>,
): Promise<{ success: true; data: T } | { success: false; response: Response }> {
  const declaredLength = request.headers.get("content-length");
  if (declaredLength && Number(declaredLength) > MAX_REQUEST_BODY_BYTES) {
    return {
      success: false,
      response: Response.json({ error: "REQUEST_TOO_LARGE" }, { status: 413 }),
    };
  }

  let body: unknown;
  try {
    if (!request.body) {
      throw new Error("Missing request body");
    }

    const reader = request.body.getReader();
    const chunks: Uint8Array[] = [];
    let totalBytes = 0;

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      totalBytes += value.byteLength;
      if (totalBytes > MAX_REQUEST_BODY_BYTES) {
        await reader.cancel();
        return {
          success: false,
          response: Response.json({ error: "REQUEST_TOO_LARGE" }, { status: 413 }),
        };
      }
      chunks.push(value);
    }

    const bytes = new Uint8Array(totalBytes);
    let offset = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, offset);
      offset += chunk.byteLength;
    }
    body = JSON.parse(new TextDecoder().decode(bytes));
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

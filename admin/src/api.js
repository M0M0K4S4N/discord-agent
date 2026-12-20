export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export async function api(path, token, { method = "GET", body, signal } = {}) {
  const multipart = body instanceof FormData;
  const json = body !== undefined && !multipart;
  const response = await fetch(path, {
    method, signal, cache: "no-store",
    headers: { ...(token ? { "X-Auth": token } : {}), ...(json ? { "Content-Type": "application/json" } : {}) },
    body: json ? JSON.stringify(body) : body,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new ApiError(response.status, data?.error || `Request failed (${response.status}).`);
  if (!data) throw new Error("Unexpected server response.");
  return data;
}

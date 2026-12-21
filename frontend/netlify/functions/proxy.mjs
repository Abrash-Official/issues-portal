export default async (req) => {
  const backend = (process.env.BACKEND_URL || "").replace(/\/+$/, "");
  if (!backend) {
    return new Response(
      JSON.stringify({ detail: "BACKEND_URL is not configured in Netlify Environment Variables" }),
      { status: 500, headers: { "content-type": "application/json" } }
    );
  }

  const url = new URL(req.url);
  let apiPath = url.pathname;
  if (apiPath.startsWith("/.netlify/functions/proxy")) {
    apiPath = "/api" + apiPath.slice("/.netlify/functions/proxy".length);
  } else if (!apiPath.startsWith("/api")) {
    apiPath = "/api" + (apiPath.startsWith("/") ? apiPath : "/" + apiPath);
  }
  const targetUrl = `${backend}${apiPath}${url.search}`;

  const headers = new Headers();
  const contentType = req.headers.get("content-type");
  if (contentType) headers.set("content-type", contentType);
  if (process.env.API_SECRET) headers.set("x-api-key", process.env.API_SECRET);

  const hasBody = !["GET", "HEAD"].includes(req.method);

  try {
    const upstream = await fetch(targetUrl, {
      method: req.method,
      headers,
      body: hasBody ? await req.arrayBuffer() : undefined,
    });

    return new Response(upstream.body, {
      status: upstream.status,
      headers: {
        "content-type": upstream.headers.get("content-type") || "application/json",
      },
    });
  } catch (err) {
    return new Response(
      JSON.stringify({ detail: `VPS unreachable: ${err.message}` }),
      { status: 502, headers: { "content-type": "application/json" } }
    );
  }
};
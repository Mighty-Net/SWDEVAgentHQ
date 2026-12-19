// Synthetic HTTP-only application. The private database sidecar is the only writer.
'use strict';
const http = require('node:http');
const { DatabaseSync } = require('node:sqlite');
const env = process.env;
const version = env.RELEASE_SLOT;

function respond(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify(body));
}

if (env.HQ_ROLE === 'database') {
  const db = new DatabaseSync(':memory:');
  db.exec("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT); INSERT INTO items VALUES (1,'synthetic')");
  const query = db.prepare('SELECT id,name FROM items ORDER BY id');
  http.createServer((_req, res) => {
    respond(res, 200, { schema: 1, rows: query.all() });
  }).listen(8080, '0.0.0.0');
} else if (env.HQ_ROLE === 'web') {
  http.createServer(async (req, res) => {
    if (req.method !== 'GET' || !['/', '/ready'].includes(req.url)) {
      return respond(res, 404, { version });
    }
    try {
      const response = await fetch('http://db:' + env.DB_PORT + '/', {
        signal: AbortSignal.timeout(1000)
      });
      const data = await response.json();
      if (!response.ok || data.schema !== 1 || data.rows.length !== 1) {
        return respond(res, 503, { version, error: 'schema' });
      }
      if (env.INJECT_500 === '1' && req.headers['x-hq-route'] === 'live') {
        return respond(res, 500, { version, error: 'application' });
      }
      return respond(res, 200, { version, data });
    } catch (error) {
      return respond(res, 503, { version, error: 'database', code: error.cause?.code || 'unavailable' });
    }
  }).listen(8080, '0.0.0.0');
} else {
  process.exitCode = 1;
}

import http from 'k6/http';
import { check, sleep } from 'k6';

import {
  BASE_URL,
  LANG,
  PASSWORD,
  SAMPLES,
  students,
} from './config.js';
import { csrfFromJar, login } from './lib/auth.js';

const scenarioName = __ENV.SCENARIO || 'student_browse';
const vus = Math.max(1, Number(__ENV.VUS || 10));
const duration = __ENV.DURATION || '1m';
const requireManifest = __ENV.REQUIRE_MANIFEST === '1';
const requireHeartbeat = __ENV.REQUIRE_HEARTBEAT === '1';

const scenario = {
  executor: 'ramping-vus',
  startVUs: 0,
  stages: [
    { duration: '15s', target: vus },
    { duration: duration, target: vus },
    { duration: '15s', target: 0 },
  ],
  gracefulRampDown: '10s',
};

export const options = {
  scenarios: { [scenarioName]: scenario },
  thresholds: {
    // The abuse scenario intentionally sends rejected payloads; it only fails
    // on 5xx. Ordinary scenarios require a clean response stream.
    http_req_failed: [scenarioName === 'progress_retry_and_abuse' ? 'rate<0.9' : 'rate<0.01'],
    http_req_duration: ['p(95)<2000', 'p(99)<5000'],
  },
};

let sessionLoggedIn = false;

function absolute(path) {
  return path && path.startsWith('http') ? path : `${BASE_URL}${path || ''}`;
}

function get(path, name) {
  return http.get(absolute(path), { tags: { name } });
}

function sampleFor(account) {
  const level = String(account.level || 1);
  return SAMPLES[level] || SAMPLES['1'] || {};
}

function pageCsrf(body) {
  const match = body.match(/name="csrfmiddlewaretoken" value="([^"]+)"/);
  return match ? match[1] : '';
}

function quizFlow(account, sample) {
  const quizPath = `/${LANG}/offerings/${sample.offering_id}/quiz/${sample.quiz_id}/`;
  let page = get(quizPath, 'quiz_page');
  check(page, { 'quiz page 200': (response) => response.status === 200 });
  if (page.status !== 200) {
    return;
  }

  let csrf = pageCsrf(page.body) || csrfFromJar(BASE_URL);
  if (!page.body.includes('data-snapshot-url=')) {
    const start = http.post(
      `${BASE_URL}${quizPath}start/`,
      { csrfmiddlewaretoken: csrf },
      {
        redirects: 0,
        headers: { 'Content-Type': 'application/x-www-form-urlencoded', Referer: `${BASE_URL}${quizPath}` },
        tags: { name: 'quiz_start' },
      },
    );
    check(start, { 'quiz start redirect': (response) => response.status === 302 });
    page = get(quizPath, 'quiz_exam_page');
    check(page, { 'quiz exam page 200': (response) => response.status === 200 });
    if (page.status !== 200) {
      return;
    }
    csrf = pageCsrf(page.body) || csrfFromJar(BASE_URL);
  }

  const snapshotMatch = page.body.match(/data-snapshot-url="([^"]+)"/);
  const ids = [];
  const questionPattern = /name="questions\[(\d+)\]\[id\]" value="(\d+)"/g;
  let question;
  while ((question = questionPattern.exec(page.body)) !== null) {
    ids.push(question[2]);
  }
  if (!snapshotMatch || ids.length === 0) {
    check(page, { 'quiz questions rendered': () => false });
    return;
  }

  const answers = {};
  ids.forEach((id) => { answers[id] = 'A'; });
  const snapshotUrl = absolute(snapshotMatch[1]);
  const snapshotCount = Math.max(1, Number(__ENV.SNAPSHOTS || 5));
  let revision = 0;
  for (let index = 0; index < snapshotCount; index += 1) {
    const response = http.post(
      snapshotUrl,
      JSON.stringify({ revision: revision, answers: answers }),
      {
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': csrf,
          Referer: `${BASE_URL}${quizPath}`,
        },
        tags: { name: 'quiz_snapshot' },
      },
    );
    check(response, { 'snapshot accepted': (item) => item.status === 200 });
    if (response.status !== 200) {
      break;
    }
    try {
      const body = response.json();
      if (Number.isSafeInteger(body.revision) && body.revision >= 0) {
        revision = body.revision + 1;
      } else {
        revision += 1;
      }
    } catch (error) {
      revision += 1;
    }
  }

  const form = { csrfmiddlewaretoken: csrf };
  ids.forEach((id, index) => {
    form[`questions[${index}][id]`] = id;
    form[`questions[${index}][answer]`] = 'A';
  });
  const submit = http.post(`${BASE_URL}${quizPath}`, form, {
    redirects: 0,
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded',
      Referer: `${BASE_URL}${quizPath}`,
    },
    tags: { name: 'quiz_submit' },
  });
  check(submit, { 'quiz submit accepted': (response) => response.status === 302 || response.status === 200 });
}

function mediaSession(sample) {
  const lessonPath = `/${LANG}/offerings/${sample.offering_id}/lesson/${sample.lesson_id}/`;
  const page = get(lessonPath, 'lesson_page');
  check(page, { 'lesson page 200': (response) => response.status === 200 });
  if (page.status !== 200) {
    return null;
  }
  const startMatch = page.body.match(/data-start-session-url="([^"]+)"/);
  const heartbeatMatch = page.body.match(/data-heartbeat-url="([^"]+)"/);
  if (!startMatch || !heartbeatMatch) {
    check(page, { 'lesson media rendered': () => false });
    return null;
  }
  const csrf = pageCsrf(page.body) || csrfFromJar(BASE_URL);
  const started = http.post(absolute(startMatch[1]), null, {
    headers: { Accept: 'application/json', 'X-CSRFToken': csrf },
    tags: { name: 'media_start' },
  });
  check(started, { 'media start 2xx': (response) => response.status >= 200 && response.status < 300 });
  if (started.status < 200 || started.status >= 300) {
    return null;
  }
  let body = {};
  try {
    body = started.json();
  } catch (error) {
    check(started, { 'media start json': () => false });
    return null;
  }
  if (!body.session_id) {
    check(started, { 'media start session': () => false });
    return null;
  }
  if (body.manifest_url) {
    const manifest = http.get(absolute(body.manifest_url), { tags: { name: 'media_manifest' } });
    if (requireManifest) {
      check(manifest, { 'manifest 200': (response) => response.status === 200 });
    }
  }
  return { sessionId: body.session_id, heartbeatUrl: absolute(heartbeatMatch[1]), csrf };
}

function heartbeat(session, sequence, ranges, name) {
  return http.post(
    session.heartbeatUrl,
    JSON.stringify({
      session_id: session.sessionId,
      ranges: ranges,
      ended: false,
      active_seconds: 5,
      playback_rate: 1,
      sequence: sequence,
    }),
    {
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': session.csrf,
      },
      tags: { name },
    },
  );
}

export default function () {
  if (students.length === 0) {
    throw new Error('No students in load_tests/k6/users.json; run the seeder first.');
  }
  const account = students[(__VU - 1) % students.length];

  if (!sessionLoggedIn) {
    sessionLoggedIn = login(BASE_URL, LANG, account.username, PASSWORD);
    check(sessionLoggedIn, { 'login succeeded': (value) => value === true });
  }
  if (!sessionLoggedIn) {
    sleep(1);
    return;
  }

  const sample = sampleFor(account);
  if (!sample.offering_id) {
    check(false, { 'sample offering available': () => false });
    return;
  }

  if (scenarioName === 'login_storm') {
    sleep(2 + Math.random() * 2);
    return;
  }

  if (scenarioName === 'student_browse') {
    const courses = get(`/${LANG}/courses/`, 'student_courses');
    check(courses, { 'courses 200': (response) => response.status === 200 });
    const offering = get(`/${LANG}/offerings/${sample.offering_id}/`, 'course_details');
    check(offering, { 'course details 200': (response) => response.status === 200 });
    const lesson = get(
      `/${LANG}/offerings/${sample.offering_id}/lesson/${sample.lesson_id}/`,
      'lesson_page',
    );
    check(lesson, { 'lesson 200': (response) => response.status === 200 });
    sleep(1 + Math.random() * 2);
    return;
  }

  if (scenarioName === 'final_quiz_storm') {
    // A quiz can be submitted once per student. Each VU takes one quiz; later
    // iterations keep the VU alive without replaying an already graded quiz.
    if (__ITER === 0) {
      quizFlow(account, sample);
    }
    sleep(1);
    return;
  }

  if (scenarioName === 'media_playback_baseline') {
    const session = mediaSession(sample);
    if (!session) {
      return;
    }
    const response = heartbeat(session, 1, [[0, 5]], 'progress_heartbeat');
    if (requireHeartbeat) {
      check(response, { 'heartbeat 200': (item) => item.status === 200 });
    }
    sleep(1);
    return;
  }

  if (scenarioName === 'progress_retry_and_abuse') {
    const session = mediaSession(sample);
    if (!session) {
      return;
    }
    const payloads = [
      [1, [[0, 5]]],
      [1, [[0, 5]]],
      [0, [[0, 5]]],
      [4, [[0, 5]]],
      [5, [[0, 5], [0, 5]]],
      [6, [[2, 8]]],
    ];
    payloads.forEach(([sequence, ranges]) => {
      const response = heartbeat(session, sequence, ranges, 'heartbeat_abuse');
      check(response, { 'no heartbeat 5xx': (item) => item.status < 500 });
      sleep(0.1);
    });
    return;
  }

  throw new Error(`Unknown SCENARIO: ${scenarioName}`);
}

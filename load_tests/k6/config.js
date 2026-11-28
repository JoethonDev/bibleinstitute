import { SharedArray } from 'k6/data';

// users.json is written by:
//   python manage.py seed_load_test_data --confirm-disposable --students 5000
// It is gitignored and contains the deterministic load-test credentials and
// one sample active-year offering/quiz/lesson per level.
const data = JSON.parse(open('./users.json'));

export const students = new SharedArray('students', () => data.students || []);
export const PASSWORD = data.password || '';
export const ADMIN = data.admin || {};
export const STAFF = data.staff || {};
export const SAMPLES = data.samples || {};
export const BASE_URL = (__ENV.BASE_URL || 'http://127.0.0.1:18000').replace(/\/+$/, '');
export const LANG = __ENV.LANG || 'en';

// The harness is local-only. Refuse to point it at production accidentally.
// lms-load-app is the private compose service name used for matrix runs.
if (
  !/^http:\/\/(127\.0\.0\.1|localhost|lms-load-app)(:\d+)?$/.test(BASE_URL)
  && __ENV.ALLOW_NON_LOCAL_LOAD !== '1'
) {
  throw new Error(
    `Refusing non-local BASE_URL ${BASE_URL}. Use ALLOW_NON_LOCAL_LOAD=1 only for a disposable non-production host.`,
  );
}

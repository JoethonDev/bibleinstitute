import http from 'k6/http';

// Django's double-submit CSRF token is in the cookie after the first GET.
// k6 shares one cookie jar per VU across requests.
export function csrfFromJar(baseUrl) {
  const cookies = http.cookieJar().cookiesForURL(baseUrl);
  const values = cookies.csrftoken || [];
  return values.length ? values[0] : '';
}

export function login(baseUrl, lang, username, password) {
  const loginUrl = `${baseUrl}/${lang}/login/`;
  const page = http.get(loginUrl, { tags: { name: 'login_page' } });
  const match = (page.body || '').match(/name="csrfmiddlewaretoken" value="([^"]+)"/);
  if (!match) {
    return false;
  }
  const response = http.post(
    loginUrl,
    {
      username: username,
      password: password,
      csrfmiddlewaretoken: match[1],
      next: `/${lang}/courses/`,
    },
    {
      redirects: 0,
      headers: {
        'Content-Type': 'application/x-www-form-urlencoded',
        Referer: loginUrl,
      },
      tags: { name: 'login_submit' },
    },
  );
  return response.status === 302;
}

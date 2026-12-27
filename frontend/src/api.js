const tokenKey = 'claimlens_csrf';
export const getToken = () => sessionStorage.getItem(tokenKey);
export const setToken = token => token ? sessionStorage.setItem(tokenKey, token) : sessionStorage.removeItem(tokenKey);
export const claimPath = id => `/workbench/claims/${encodeURIComponent(id)}`;
export const fileUrl = path => `/backend${path}`;

export async function api(path, options = {}) {
  const headers = new Headers(options.headers);
  const token = getToken();
  if (token) headers.set('X-CSRF-Token', token);
  let body = options.body;
  if (body && !(body instanceof FormData) && typeof body !== 'string') {
    headers.set('Content-Type', 'application/json');
    body = JSON.stringify(body);
  }
  const response = await fetch(`/backend${path}`, {...options, body, headers, credentials: 'same-origin'});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(typeof data.detail === 'string' ? data.detail.replaceAll('_', ' ') : `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return data;
}
export const post = (path, body = {}) => api(path, {method: 'POST', body});

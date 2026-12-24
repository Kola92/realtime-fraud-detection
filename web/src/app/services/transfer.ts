import { HttpRequest } from '@angular/common/http';

/** The only paths the server render fetches, and so the only ones it hands to the browser. */
export const SERVER_PATHS = ['/api/v1/stats', '/api/v1/model'];

export function transferredOnly(request: HttpRequest<unknown>): boolean {
  const path = new URL(request.url, 'http://local').pathname;
  return SERVER_PATHS.includes(path);
}

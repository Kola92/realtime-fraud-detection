import { ApplicationConfig, provideBrowserGlobalErrorListeners } from '@angular/core';
import { provideHttpClient, withFetch } from '@angular/common/http';
import { provideRouter } from '@angular/router';
import { provideClientHydration, withHttpTransferCacheOptions } from '@angular/platform-browser';
import { routes } from './app.routes';
import { transferredOnly } from './services/transfer';

export const appConfig: ApplicationConfig = {
  providers: [
    provideBrowserGlobalErrorListeners(),
    provideRouter(routes),
    provideHttpClient(withFetch()),
    // What the server render fetched (stats and model only) reaches the browser in the page,
    // so the browser doesn't fetch it again (decision A).
    provideClientHydration(withHttpTransferCacheOptions({ filter: transferredOnly })),
  ],
};

import { ChangeDetectionStrategy, Component, PLATFORM_ID, inject } from '@angular/core';
import { isPlatformServer } from '@angular/common';

@Component({
  selector: 'app-about',
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <h1>About this demo</h1>
    <p>Every event is simulated. No real card or account data is used.</p>
    <p data-testid="rendered">Rendered {{ where }} at {{ at }}{{ node }}</p>
  `,
})
export class About {
  readonly where = isPlatformServer(inject(PLATFORM_ID)) ? 'on the server' : 'in the browser';
  readonly at = new Date().toISOString();
  // Spike evidence: which Node the server render ran on (step 8b plan review, change 5).
  readonly node = isPlatformServer(inject(PLATFORM_ID))
    ? ` with Node ${(globalThis as { process?: { version: string } }).process?.version}`
    : '';
}

import { ChangeDetectionStrategy, Component } from '@angular/core';
import { ApiClient } from '../services/api-client';
import { LiveFeed } from '../services/live-feed';
import { Dashboard, SAMPLE_MODE } from '../dashboard/dashboard';
import { SampleApi, SampleFeed } from './sample-feed';

/** The dashboard on recorded events (step 8b-5): something to look at while the free demo
 * server wakes, and the populated page for the visual review before 8c. Clearly labelled. */
@Component({
  selector: 'app-sample-page',
  imports: [Dashboard],
  changeDetection: ChangeDetectionStrategy.OnPush,
  providers: [
    { provide: LiveFeed, useClass: SampleFeed },
    { provide: ApiClient, useClass: SampleApi },
    { provide: SAMPLE_MODE, useValue: true },
  ],
  template: `<app-dashboard />`,
})
export class SamplePage {}

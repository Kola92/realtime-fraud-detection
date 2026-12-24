import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideRouter } from '@angular/router';
import { FEED_CLOCK, SOCKET_FACTORY } from '../services/live-feed';
import { SamplePage } from './sample-page';

describe('SamplePage', () => {
  it('makes no HTTP requests and opens no socket (8b visual review, 5)', async () => {
    const openSocket = vi.fn();
    TestBed.configureTestingModule({
      imports: [SamplePage],
      providers: [
        provideRouter([]),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: SOCKET_FACTORY, useValue: openSocket },
        {
          provide: FEED_CLOCK,
          useValue: {
            now: () => 0,
            setTimeout: vi.fn(),
            clearTimeout: vi.fn(),
            setInterval: vi.fn(() => 1),
            clearInterval: vi.fn(),
          },
        },
      ],
    });
    const fixture = TestBed.createComponent(SamplePage);
    await fixture.whenStable();
    const el = fixture.nativeElement as HTMLElement;
    // The page rendered, with its recorded stats and the browser-only alerts loaded.
    expect(el.querySelector('.sample-banner')).not.toBeNull();
    expect(el.querySelectorAll('.alerts li').length).toBeGreaterThan(0);
    TestBed.inject(HttpTestingController).verify();
    expect(openSocket).not.toHaveBeenCalled();
  });
});

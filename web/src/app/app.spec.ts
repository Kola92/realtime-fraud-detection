import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { App } from './app';
import { routes } from './app.routes';
import { Dashboard } from './dashboard/dashboard';

describe('App', () => {
  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [App],
      providers: [provideRouter(routes)],
    }).compileComponents();
  });

  it('renders the navigation to both routes', async () => {
    const fixture = TestBed.createComponent(App);
    await fixture.whenStable();
    const links = [...(fixture.nativeElement as HTMLElement).querySelectorAll('nav a')];
    expect(links.map((a) => a.getAttribute('href'))).toEqual(['/', '/about']);
  });

  it('keeps the live dashboard at /, and never redirects to the sample view', () => {
    expect(routes.find((r) => r.path === '')?.component).toBe(Dashboard);
    expect(routes.some((r) => r.redirectTo !== undefined)).toBe(false);
  });
});

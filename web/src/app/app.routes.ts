import { Routes } from '@angular/router';
import { Dashboard } from './dashboard/dashboard';
import { About } from './about/about';

export const routes: Routes = [
  { path: '', component: Dashboard, title: 'Real-time fraud detection' },
  { path: 'about', component: About, title: 'How it works · Real-time fraud detection' },
  {
    path: 'sample',
    loadComponent: () => import('./sample/sample-page').then((m) => m.SamplePage),
    title: 'Sample data · Real-time fraud detection',
  },
];

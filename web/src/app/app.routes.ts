import { Routes } from '@angular/router';
import { Dashboard } from './dashboard/dashboard';
import { About } from './about/about';

export const routes: Routes = [
  { path: '', component: Dashboard, title: 'Real-time fraud detection' },
  { path: 'about', component: About, title: 'About this demo' },
];

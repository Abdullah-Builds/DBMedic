import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import '@fontsource/commit-mono/400.css'
import '@fontsource/commit-mono/700.css'
import '@fontsource-variable/inter'
import './index.css'
import App from './App'

const root = document.getElementById('root')
if (!root) throw new Error('Missing application root')

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
)

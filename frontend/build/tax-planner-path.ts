// nginx hands these to the tax planner, so the service worker must not answer them with the app shell.
export const TAX_PLANNER_PATH = /^\/tax(?=[/?]|$)/

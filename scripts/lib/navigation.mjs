/** Open the same full navigation a maintainer uses, preserving live page state and guards. */
export async function professionalNavigation(page) {
  const nav = page.getByRole('navigation', {name: '主导航', exact: true})
  const toggle = nav.getByRole('button', {name: '切换到专业导航', exact: true})
  await nav.waitFor()
  if (await toggle.isVisible()) await toggle.click()
  await nav.getByRole('button', {name: '切换到日常导航', exact: true}).waitFor()
}

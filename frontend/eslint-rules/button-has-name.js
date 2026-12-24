// jsx-a11y assumes any custom component may render a label, so it passes
// <Button><Trash2 /></Button>. Here an element names its button only through text,
// an expression that may be text, or a naming prop.

const NAMING_PROPS = new Set(['aria-label', 'aria-labelledby', 'title', 'alt', 'children', 'i18nKey'])

function attributeName(attribute) {
  return attribute.type === 'JSXAttribute' ? attribute.name.name : null
}

// A spread may carry any of the naming props.
function hasNamingProp(element) {
  return element.openingElement.attributes.some(
    (attribute) => attribute.type === 'JSXSpreadAttribute' || NAMING_PROPS.has(attributeName(attribute)),
  )
}

function attributeValue(attribute) {
  return attribute.value?.expression ? attribute.value.expression.value : attribute.value?.value
}

function isAriaHidden(element) {
  return element.openingElement.attributes.some((attribute) => {
    if (attributeName(attribute) !== 'aria-hidden') return false
    const value = attributeValue(attribute)
    return value !== false && value !== 'false'
  })
}

// `hidden` without a variant removes the element at the narrowest width, so its
// text names nothing on a phone, whatever a later `sm:inline` does.
function hasHiddenClass(element) {
  return element.openingElement.attributes.some((attribute) => {
    const value = attributeName(attribute) === 'className' && attributeValue(attribute)
    return typeof value === 'string' && value.split(/\s+/).includes('hidden')
  })
}

function mayName(node) {
  switch (node.type) {
    case 'JSXText':
      return node.value.trim() !== ''
    case 'JSXExpressionContainer':
      return mayName(node.expression)
    case 'JSXEmptyExpression':
      return false
    case 'JSXElement':
      return !isAriaHidden(node) && !hasHiddenClass(node) && (hasNamingProp(node) || node.children.some(mayName))
    case 'JSXFragment':
      return node.children.some(mayName)
    case 'ConditionalExpression':
      return mayName(node.consequent) || mayName(node.alternate)
    case 'LogicalExpression':
      return node.operator === '&&' ? mayName(node.right) : mayName(node.left) || mayName(node.right)
    case 'Literal':
      return typeof node.value === 'number' || (typeof node.value === 'string' && node.value.trim() !== '')
    default:
      return !(node.type === 'Identifier' && node.name === 'undefined')
  }
}

function holdsElement(node) {
  if (node.type === 'JSXElement') return true
  if (node.type === 'JSXFragment') return node.children.some(holdsElement)
  if (node.type === 'JSXExpressionContainer') return holdsElement(node.expression)
  if (node.type === 'ConditionalExpression') return holdsElement(node.consequent) || holdsElement(node.alternate)
  if (node.type === 'LogicalExpression') return holdsElement(node.left) || holdsElement(node.right)
  return false
}

export default {
  meta: {
    type: 'problem',
    schema: [],
    messages: {
      unnamed:
        'This button holds only elements, so it has no accessible name. Add aria-label={t(...)}, or visible or sr-only text.',
    },
  },
  create(context) {
    return {
      JSXElement(node) {
        const { name } = node.openingElement
        if (name.type !== 'JSXIdentifier' || (name.name !== 'Button' && name.name !== 'button')) return
        // A hidden button is not in the accessibility tree at all.
        if (isAriaHidden(node) || hasNamingProp(node) || !node.children.some(holdsElement) || node.children.some(mayName)) return
        context.report({ node: node.openingElement, messageId: 'unnamed' })
      },
    }
  },
}

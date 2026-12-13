import { compositionFields, propertyEditor } from './registry';

@propertyEditor('value', 'json_array', Array.isArray)
@compositionFields('value')
export class VarNode {
    static get type() {
        return 'var';
    }
}
